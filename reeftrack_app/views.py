import os
import json
import tempfile
import shutil
from decimal import Decimal
from urllib.parse import quote
from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.http import Http404
from django.contrib.auth import login, authenticate, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST, require_GET
from django.views.decorators.csrf import csrf_protect
from django_ratelimit.decorators import ratelimit
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.db.models import Count, Q, Prefetch, Case, When, Value, Exists, OuterRef
from django.db import transaction
from django.core.cache import cache
from .geoutils import centroid_of, parse_geometry_file, parse_manual_polygon, parse_decimal as _parse_decimal, apply_boundary_simple
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync
from django.utils import timezone
from django.http import JsonResponse
from .forms import RegisterForm, LoginForm, AdminCreateUserForm, UserProfileForm, CustomPasswordChangeForm, GoogleProfileForm, _resolve_other, _SPECIFY_CHOICES
from .decorators import admin_required, curator_required, contributor_required
from .models import (
    UserProfile, Province, Municipality, Barangay, Assessment,
    Transect, Species, SpeciesAlias, TransectSpecies, AssessmentImage, Contributor,
    CustomMethodology, BarangayTransect
)

User = get_user_model()


def notify_assessment_refresh(action=''):
    """Push a refresh signal to all connected assessment sync clients."""
    try:
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            'assessments',
            {
                'type': 'assessment.refresh',
                'action': action,
            }
        )
    except Exception:
        pass


def create_assessment_notification(user, assessment, notif_type, title, message):
    """Create a notification for a user about an assessment."""
    from .models import Notification
    Notification.objects.create(
        user=user,
        assessment=assessment,
        notification_type=notif_type,
        title=title,
        message=message,
    )
    notify_notification_refresh(user.id)


def notify_notification_refresh(user_id):
    """Push a notification update signal to a specific user via WebSocket."""
    try:
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            'notifications_%s' % user_id,
            {
                'type': 'notification.refresh',
            }
        )
    except Exception:
        pass


def _location_boundary_json(location):
    """Serialize a location's simplified boundary to a JSON string (or 'null')."""
    boundary = getattr(location, 'boundary_simple', None) if location else None
    return json.dumps(boundary) if boundary else 'null'


def _assessment_boundary_context(assessment):
    """Barangay + municipality boundary JSON strings for map overlays."""
    return {
        'barangay_boundary': _location_boundary_json(assessment.barangay),
        'municipality_boundary': _location_boundary_json(assessment.municipality),
    }


def home(request):
    """Public home page"""
    recent_assessments = Assessment.objects.filter(
        status='approved'
    ).select_related('municipality', 'barangay').order_by('-approved_at')[:6]

    return render(request, 'public/index.html', {
        'recent_assessments': recent_assessments,
        'active_page': 'home',
    })

def public_assessment_detail(request, assessment_id):
    """Public: View approved assessment details (no login required)."""
    assessment = get_object_or_404(
        Assessment.objects.select_related(
            'municipality', 'barangay', 'uploaded_by', 'reviewed_by'
        ).prefetch_related('transects__species_data__species', 'images'),
        id=assessment_id,
        status='approved',
    )
    transects = assessment.transects.prefetch_related(
        Prefetch('species_data', queryset=TransectSpecies.objects.select_related('species').order_by(
            Case(When(depth='shallow', then=0), When(depth='deep', then=1)),
            'species__major_category', 'species__sub_category'
        ))
    ).all()

    parsed_species = []
    has_species_records = TransectSpecies.objects.filter(transect__assessment=assessment).exists()
    if not has_species_records:
        for transect in transects:
            if transect.shallow_excel and os.path.exists(transect.shallow_excel.path):
                sp, _ = parse_cpc_excel(transect.shallow_excel.path)
                for s in sp:
                    s['depth'] = 'Shallow'
                    s['transect_id'] = transect.id
                    s['transect_number'] = transect.transect_number
                    s['display_sub_category'] = Species._sentence_case(s['sub_category'])
                    s['display_major_category'] = Species._sentence_case(s['major_category'])
                    parsed_species.append(s)
            if transect.deep_excel and os.path.exists(transect.deep_excel.path):
                sp, _ = parse_cpc_excel(transect.deep_excel.path)
                for s in sp:
                    s['depth'] = 'Deep'
                    s['transect_id'] = transect.id
                    s['transect_number'] = transect.transect_number
                    s['display_sub_category'] = Species._sentence_case(s['sub_category'])
                    s['display_major_category'] = Species._sentence_case(s['major_category'])
                    parsed_species.append(s)

    return render(request, 'public/assessment_detail.html', {
        'assessment': assessment,
        'transects': transects,
        'parsed_species': parsed_species,
        'has_species_records': has_species_records,
        **_assessment_boundary_context(assessment),
    })

def about(request):
    """Public about page"""
    return render(request, 'public/about.html', {'active_page': 'about'})

def register(request):
    """Registration page - Only allows contributor role"""
    if request.user.is_authenticated:
        return redirect('dashboard')

    from .audit import log_security_event

    if request.method == 'POST':
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save()
            log_security_event('account_created', request=request, user=user, details={'email': user.email})
            messages.success(
                request, 
                f'Registration successful! Welcome {user.email}! '
                'Your account is pending approval. '
                'You will be notified once an admin approves your account.'
            )
            return redirect('login')
        else:
            error_list = []
            for field, errors in form.errors.items():
                label = form[field].label if field in form.fields else field.replace('_', ' ').title()
                for err in errors:
                    error_list.append(f"{label}: {err}")
            messages.error(request, '\n'.join(error_list) if error_list else 'Please correct the errors below.')
    else:
        form = RegisterForm()
    
    return render(request, 'public/register.html', {'form': form})

def login_view(request):
    """Public login page - email + password"""
    if request.user.is_authenticated:
        return redirect('dashboard')

    from .security import is_locked_out, record_failed_login_for_view, clear_login_failures
    from .audit import log_security_event

    if request.method == 'POST':
        form = LoginForm(request.POST)
        if form.is_valid():
            email = form.cleaned_data.get('email')
            password = form.cleaned_data.get('password')

            # Check account lockout by email AND by IP
            if is_locked_out(email) or is_locked_out(request.META.get('REMOTE_ADDR', '')):
                log_security_event('login_locked', request=request, details={'email': email})
                messages.error(request, 'Too many failed attempts. Please try again in 15 minutes.')
                return render(request, 'public/login.html', {'form': form})

            user = authenticate(email=email, password=password)

            if user is not None:
                if not user.is_active:
                    # Don't reveal if account is deactivated — same error as wrong password
                    record_failed_login_for_view(request, email)
                    log_security_event('login_failed', request=request, details={'email': email, 'reason': 'deactivated'})
                    messages.error(request, 'Invalid email or password.')
                    return render(request, 'public/login.html', {'form': form})

                if hasattr(user, 'profile'):
                    if user.profile.status == 'approved':
                        clear_login_failures(email)
                        clear_login_failures(request.META.get('REMOTE_ADDR', ''))
                        login(request, user)
                        log_security_event('login_success', request=request, user=user)
                        messages.success(request, f'Welcome back {user.profile.get_full_name() or user.email}!')
                        return redirect('dashboard')
                    elif user.profile.status == 'pending':
                        messages.warning(
                            request,
                            'Your account is pending approval. '
                            'Please wait for an admin or curator to approve your account.'
                        )
                    elif user.profile.status == 'rejected':
                        messages.warning(
                            request,
                            'Your account is pending approval. '
                            'Please wait for an admin or curator to approve your account.'
                        )
                else:
                    messages.error(request, 'Invalid email or password.')
            else:
                # Wrong password — record failure, generic error
                locked = record_failed_login_for_view(request, email)
                if locked:
                    log_security_event('login_locked', request=request, details={'email': email})
                    messages.error(request, 'Too many failed attempts. Please try again in 15 minutes.')
                else:
                    log_security_event('login_failed', request=request, details={'email': email})
                    messages.error(request, 'Invalid email or password.')
        else:
            messages.error(request, 'Invalid email or password.')
    else:
        form = LoginForm()

    return render(request, 'public/login.html', {
        'form': form,
        'status': request.GET.get('status', ''),
        'google_oauth_configured': bool(settings.GOOGLE_OAUTH2_CLIENT_ID and settings.GOOGLE_OAUTH2_CLIENT_SECRET),
    })

@login_required
def logout_view(request):
    from .audit import log_security_event
    log_security_event('logout', request=request)
    logout(request)
    messages.info(request, 'You have been logged out.')
    return redirect('home')

@login_required
def dashboard(request):
    """Redirect to role-specific dashboard"""
    profile = getattr(request.user, 'profile', None)
    # Keep the approval workflow intact: pending/rejected users (e.g. fresh
    # Google sign-ins) cannot enter the app yet.
    if profile is not None and profile.status != 'approved':
        logout(request)
        return redirect(reverse('login') + '?status=pending')

    user_role = profile.role if profile else 'contributor'

    if user_role == 'admin':
        return redirect('admin_dashboard')
    elif user_role == 'curator':
        return redirect('curator_dashboard')
    else:
        return redirect('contributor_dashboard')


@login_required
def complete_google_profile(request):
    """Profile-completion step for users who signed in with Google."""
    profile = getattr(request.user, 'profile', None)
    if profile is None:
        return redirect('dashboard')
    if profile.profile_completed:
        return redirect('dashboard')

    if request.method == 'POST':
        form = GoogleProfileForm(request.POST)
        if form.is_valid():
            user = request.user
            user.first_name = form.cleaned_data['first_name']
            user.last_name = form.cleaned_data['last_name']
            user.save(update_fields=['first_name', 'last_name'])
            profile.middle_initial = form.cleaned_data.get('middle_initial', '')
            profile.suffix = form.cleaned_data.get('suffix', '')
            profile.affiliation = _resolve_other(form.cleaned_data.get('affiliation', ''), form.cleaned_data.get('affiliation_other', ''))
            profile.position = _resolve_other(form.cleaned_data.get('position', ''), form.cleaned_data.get('position_other', ''))
            profile.profile_completed = True
            profile.save()
            if profile.status != 'approved':
                logout(request)
                return redirect(reverse('login') + '?status=pending')
            messages.success(
                request,
                f'Welcome {profile.get_full_name() or user.email}! Your profile is complete.'
            )
            return redirect('dashboard')
        else:
            error_list = []
            for field, errors in form.errors.items():
                label = form[field].label if field in form.fields else field.replace('_', ' ').title()
                for err in errors:
                    error_list.append(f"{label}: {err}")
            messages.error(request, '\n'.join(error_list) if error_list else 'Please correct the errors below.')
    else:
        form = GoogleProfileForm(initial={
            'first_name': request.user.first_name,
            'last_name': request.user.last_name,
        })

    return render(request, 'profile/complete_google.html', {'form': form})

def _dashboard_assessment_summary(province_id=None, municipality_id=None, base_qs=None):
    """Assessment stats (optionally scoped to a province/municipality) plus the
    recent approved/pending lists used by the admin dashboard."""
    from django.utils import timezone
    from datetime import timedelta

    qs = base_qs if base_qs is not None else Assessment.objects.all()
    if municipality_id:
        qs = qs.filter(municipality_id=municipality_id)
    elif province_id:
        qs = qs.filter(municipality__province_id=province_id)

    thirty_days_ago = timezone.now() - timedelta(days=30)
    return {
        'total_assessments': qs.count(),
        'pending_assessments': qs.filter(status='submitted').count(),
        'approved_assessments': qs.filter(status='approved').count(),
        'rejected_assessments': qs.filter(status='rejected').count(),
        'recent_uploads': qs.filter(created_at__gte=thirty_days_ago).count(),
        'recent_approvals': qs.filter(approved_at__gte=thirty_days_ago).count(),
        'recent_approved': (
            qs.filter(status='approved')
            .select_related('municipality', 'barangay', 'uploaded_by')
            .order_by('-approved_at')[:5]
        ),
        'recent_pending': (
            qs.filter(status='submitted')
            .select_related('municipality', 'barangay', 'uploaded_by')
            .order_by('-created_at')[:5]
        ),
    }


@login_required
@admin_required
def admin_dashboard(request):
    """Admin dashboard with user stats, assessment stats and a filterable coverage map."""
    from django.db.models import Count

    total_users = User.objects.count()

    # Only count pending contributors (admins and curators are auto-approved)
    pending_count = UserProfile.objects.filter(role='contributor', status='pending').count()
    approved_count = UserProfile.objects.filter(status='approved').count()

    # Location & species stats
    total_provinces = Province.objects.count()
    total_municipalities = Municipality.objects.count()
    total_barangays = Barangay.objects.count()
    total_species = Species.objects.count()
    total_families = Species.objects.values('major_category').distinct().count()

    # Coverage: locations that actually have at least one assessment
    assessed_municipalities = Assessment.objects.values('municipality_id').distinct().count()
    assessed_barangays = Assessment.objects.values('barangay_id').distinct().count()
    assessed_provinces = Assessment.objects.values('municipality__province_id').distinct().count()

    context = {
        'total_users': total_users,
        'pending_count': pending_count,
        'approved_count': approved_count,
        'total_provinces': total_provinces,
        'total_municipalities': total_municipalities,
        'total_barangays': total_barangays,
        'total_species': total_species,
        'total_families': total_families,
        'assessed_municipalities': assessed_municipalities,
        'assessed_barangays': assessed_barangays,
        'assessed_provinces': assessed_provinces,
    }
    context.update(_dashboard_assessment_summary())
    context['filter_provinces'] = Province.objects.order_by('name').only('id', 'name')

    return render(request, 'admin/dashboard.html', context)


@login_required
@admin_required
def admin_dashboard_map(request):
    """AJAX: map geometry + assessment counts for the admin dashboard.

    The level follows the current drill-down:
      - no province            -> province polygons
      - province               -> that province's municipality polygons
      - province + municipality -> that municipality's barangay polygons

    Every item carries per-status counts so the client can narrow the map by
    status without another request.
    """
    province_id, municipality_id = _coverage_map_ids(request)
    resp = JsonResponse(_coverage_map_payload(
        Assessment.objects.all(), province_id, municipality_id))
    resp['Cache-Control'] = 'no-store'
    return resp


def _coverage_map_ids(request):
    province_id = request.GET.get('province_id') or None
    if province_id and not str(province_id).isdigit():
        province_id = None
    municipality_id = request.GET.get('municipality_id') or None
    if municipality_id and not str(municipality_id).isdigit():
        municipality_id = None
    return province_id, municipality_id


def _coverage_map_payload(base_qs, province_id=None, municipality_id=None):
    """Map geometry + per-status counts for the current drill-down level.

    Administrative polygons are only context; coverage colour always comes from
    the assessed barangays returned alongside them.
    """
    if municipality_id:
        municipality = (Municipality.objects.select_related('province')
                        .only('id', 'name', 'boundary_simple', 'province_id',
                              'province__id', 'province__name')
                        .filter(id=municipality_id).first())
        if municipality:
            province = municipality.province
            return {
                'level': 'barangay',
                'province': {'id': province.id, 'name': province.name},
                'municipality': {'id': municipality.id, 'name': municipality.name},
                'municipality_boundary': municipality.boundary_simple,
                'municipalities': list(
                    Municipality.objects.filter(province_id=province.id)
                    .order_by('name').values('id', 'name')
                ),
                'barangays': _assessed_barangays(
                    base_qs, municipality_id=municipality.id),
            }

    if province_id:
        province = Province.objects.filter(id=province_id).only('id', 'name').first()
        return {
            'level': 'municipality',
            'province': {'id': province.id, 'name': province.name} if province else None,
            'municipalities': _municipality_coverage(province_id, base_qs),
            'barangays': _assessed_barangays(base_qs, province_id=province_id),
        }

    return {
        'level': 'province',
        'provinces': _province_coverage(base_qs),
        'barangays': _assessed_barangays(base_qs),
    }


def _province_coverage(base_qs):
    """Province polygons + per-province assessment counts for a base queryset."""
    from django.db.models import Count

    prov_counts = {}
    for pid, status, cnt in base_qs.values_list(
        'municipality__province_id', 'status'
    ).annotate(c=Count('id')):
        prov_counts.setdefault(pid, {})[status] = cnt

    provinces = []
    for p in Province.objects.defer('boundary').order_by('name'):
        sc = prov_counts.get(p.id, {})
        provinces.append({
            'id': p.id,
            'name': p.name,
            'boundary': p.boundary_simple,
            'total': sum(sc.values()),
            'approved': sc.get('approved', 0),
            'submitted': sc.get('submitted', 0),
            'rejected': sc.get('rejected', 0),
        })
    return provinces


def _approved_transect_map(base_qs, barangay_ids):
    """Transects of each barangay's most recent approved assessment.

    Returned shape::

        {barangay_id: {'assessment_id': .., 'date': 'YYYY-MM-DD',
                       'transects': [{'n': 1, 's': [[lat, lng], [lat, lng]],
                                      'd': [[lat, lng], [lat, lng]]}, ...]}}
    """
    if not barangay_ids:
        return {}

    rows = (base_qs.filter(barangay_id__in=barangay_ids, status='approved')
            .order_by('barangay_id', '-assessment_date', '-approved_at', '-created_at')
            .values_list('id', 'barangay_id', 'assessment_date'))
    latest = {}
    dates = {}
    for aid, bid, date in rows:
        dates[aid] = date
        latest.setdefault(bid, aid)
    if not latest:
        return {}

    lines = {}
    rows = (Transect.objects.filter(assessment_id__in=set(latest.values()))
            .order_by('assessment_id', 'transect_number')
            .values('assessment_id', 'transect_number',
                    'shallow_start_lat', 'shallow_start_lng',
                    'shallow_end_lat', 'shallow_end_lng',
                    'deep_start_lat', 'deep_start_lng',
                    'deep_end_lat', 'deep_end_lng'))
    for t in rows:
        item = {'n': t['transect_number']}
        s = (t['shallow_start_lat'], t['shallow_start_lng'],
             t['shallow_end_lat'], t['shallow_end_lng'])
        if all(v is not None for v in s):
            item['s'] = [[float(s[0]), float(s[1])], [float(s[2]), float(s[3])]]
        d = (t['deep_start_lat'], t['deep_start_lng'],
             t['deep_end_lat'], t['deep_end_lng'])
        if all(v is not None for v in d):
            item['d'] = [[float(d[0]), float(d[1])], [float(d[2]), float(d[3])]]
        if 's' in item or 'd' in item:
            lines.setdefault(t['assessment_id'], []).append(item)

    out = {}
    for bid, aid in latest.items():
        if aid in lines:
            date = dates[aid]
            out[bid] = {
                'assessment_id': aid,
                'date': str(date) if date else '',
                'transects': lines[aid],
            }
    return out


def _assessed_barangays(base_qs, province_id=None, municipality_id=None):
    """Barangays that carry assessments (optionally scoped) with per-status counts."""
    from django.db.models import Count

    qs = base_qs
    if municipality_id:
        qs = qs.filter(municipality_id=municipality_id)
    elif province_id:
        qs = qs.filter(municipality__province_id=province_id)

    counts = {}
    for bid, status, cnt in qs.values_list(
        'barangay_id', 'status'
    ).annotate(c=Count('id')):
        counts.setdefault(bid, {})[status] = cnt
    if not counts:
        return []

    latest_map = _approved_transect_map(qs, list(counts.keys()))

    out = []
    rows = (Barangay.objects.filter(id__in=list(counts.keys()))
            .select_related('municipality')
            .only('id', 'name', 'municipality_id', 'boundary_simple',
                  'municipality__name', 'municipality__province_id')
            .order_by('name'))
    for b in rows:
        sc = counts.get(b.id, {})
        out.append({
            'id': b.id,
            'name': b.name,
            'municipality': b.municipality.name if b.municipality_id else None,
            'municipality_id': b.municipality_id,
            'province_id': b.municipality.province_id if b.municipality_id else None,
            'boundary': b.boundary_simple,
            'total': sum(sc.values()),
            'approved': sc.get('approved', 0),
            'submitted': sc.get('submitted', 0),
            'rejected': sc.get('rejected', 0),
            'approved_transects': latest_map.get(b.id),
        })
    return out


def _barangay_coverage(municipality_id, base_qs):
    """Barangays that carry assessments in a municipality, with per-status counts."""
    return _assessed_barangays(base_qs, municipality_id=municipality_id)


def _municipality_coverage(province_id, base_qs):
    """Municipality polygons + per-municipality assessment counts within a province."""
    from django.db.models import Count

    mun_counts = {}
    for mid, status, cnt in base_qs.filter(
        municipality__province_id=province_id
    ).values_list('municipality_id', 'status').annotate(c=Count('id')):
        mun_counts.setdefault(mid, {})[status] = cnt

    municipalities = []
    for m in Municipality.objects.filter(province_id=province_id).defer('boundary').order_by('name'):
        sc = mun_counts.get(m.id, {})
        municipalities.append({
            'id': m.id,
            'name': m.name,
            'boundary': m.boundary_simple,
            'total': sum(sc.values()),
            'approved': sc.get('approved', 0),
            'submitted': sc.get('submitted', 0),
            'rejected': sc.get('rejected', 0),
        })
    return municipalities


def _dashboard_stats_payload(base_qs, province_id=None, municipality_id=None):
    """Numeric status summary (optionally scoped) for dashboard maps."""
    summary = _dashboard_assessment_summary(
        province_id, municipality_id, base_qs=base_qs)
    label = None
    if municipality_id:
        m = Municipality.objects.filter(id=municipality_id).only('name').first()
        label = m.name if m else None
    elif province_id:
        p = Province.objects.filter(id=province_id).only('name').first()
        label = p.name if p else None
    return {
        'total': summary['total_assessments'],
        'pending': summary['pending_assessments'],
        'approved': summary['approved_assessments'],
        'rejected': summary['rejected_assessments'],
        'label': label,
    }


@login_required
@curator_required
def curator_dashboard_map(request):
    """AJAX: coverage map scoped to all assessments (curator scope)."""
    province_id, municipality_id = _coverage_map_ids(request)
    resp = JsonResponse(_coverage_map_payload(
        Assessment.objects.all(), province_id, municipality_id))
    resp['Cache-Control'] = 'no-store'
    return resp


@login_required
@curator_required
def curator_dashboard_stats(request):
    """AJAX: assessment status summary for the curator coverage map."""
    province_id, municipality_id = _coverage_map_ids(request)
    return JsonResponse(_dashboard_stats_payload(
        Assessment.objects.all(), province_id, municipality_id))


@login_required
@contributor_required
def contributor_dashboard_map(request):
    """AJAX: province coverage map scoped to the contributor's own assessments."""
    base_qs = Assessment.objects.filter(uploaded_by=request.user)
    resp = JsonResponse({'provinces': _province_coverage(base_qs)})
    resp['Cache-Control'] = 'no-store'
    return resp


@login_required
@contributor_required
def contributor_dashboard_stats(request):
    """AJAX: assessment status summary for a contributor's own coverage map."""
    province_id = request.GET.get('province_id') or None
    base_qs = Assessment.objects.filter(uploaded_by=request.user)
    return JsonResponse(_dashboard_stats_payload(base_qs, province_id))


@login_required
@admin_required
def admin_dashboard_stats(request):
    """AJAX: dashboard assessment stats scoped to an optional province/municipality."""
    from django.template.loader import render_to_string

    province_id = request.GET.get('province_id') or None
    municipality_id = request.GET.get('municipality_id') or None
    summary = _dashboard_assessment_summary(province_id, municipality_id)

    label = None
    if municipality_id:
        m = Municipality.objects.filter(id=municipality_id).first()
        label = m.name if m else None
    elif province_id:
        p = Province.objects.filter(id=province_id).first()
        label = p.name if p else None

    pending_html = render_to_string(
        'admin/dashboard_recent.html',
        {'items': summary['recent_pending'], 'mode': 'pending'},
        request=request,
    )
    approved_html = render_to_string(
        'admin/dashboard_recent.html',
        {'items': summary['recent_approved'], 'mode': 'approved'},
        request=request,
    )

    return JsonResponse({
        'total': summary['total_assessments'],
        'pending': summary['pending_assessments'],
        'approved': summary['approved_assessments'],
        'rejected': summary['rejected_assessments'],
        'recent_uploads': summary['recent_uploads'],
        'recent_approvals': summary['recent_approvals'],
        'pending_html': pending_html,
        'approved_html': approved_html,
        'label': label,
    })

@login_required
@admin_required
def _admin_manage_users_filter_context(request):
    """
    Return the paginated/filtered users context shared by the full page and the
    AJAX results partial. Keeps server-side filtering in one place.
    """
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger

    users = User.objects.all().select_related('profile').order_by('-date_joined')

    role_filter = request.GET.get('role', '')
    status_filter = request.GET.get('status', '')
    search_query = request.GET.get('search', '')

    if role_filter:
        users = users.filter(profile__role=role_filter)
    if status_filter:
        users = users.filter(profile__status=status_filter)
    if search_query:
        users = users.filter(
            Q(email__icontains=search_query) |
            Q(first_name__icontains=search_query) |
            Q(last_name__icontains=search_query)
        ).distinct()

    filtered_count = users.count()

    paginator = Paginator(users, 10)
    page = request.GET.get('page', 1)
    try:
        users_page = paginator.page(page)
    except PageNotAnInteger:
        users_page = paginator.page(1)
    except EmptyPage:
        users_page = paginator.page(paginator.num_pages)

    return {
        'users': users_page,
        'page_obj': users_page,
        'filtered_count': filtered_count,
        'role_filter': role_filter,
        'status_filter': status_filter,
        'search_query': search_query,
    }


@login_required
@admin_required
def admin_manage_users(request):
    """
    Admin view to manage all users with dropdown actions
    Admins cannot see edit/delete options for other admins
    """
    context = _admin_manage_users_filter_context(request)

    # Stat counts (unfiltered)
    all_users = User.objects.all().select_related('profile')
    context.update({
        'role_choices': UserProfile.ROLE_CHOICES,
        'status_choices': UserProfile.STATUS_CHOICES,
        'is_superuser': request.user.is_superuser,
        'role_admin_count': all_users.filter(profile__role='admin').count(),
        'role_curator_count': all_users.filter(profile__role='curator').count(),
        'role_contributor_count': all_users.filter(profile__role='contributor').count(),
        'pending_count': all_users.filter(profile__status='pending').count(),
    })

    return render(request, 'admin/manage_users/index.html', context)


@login_required
@admin_required
def admin_manage_users_ajax(request):
    """AJAX: Render only the filtered users results (chips, info bar, table, pagination)."""
    context = _admin_manage_users_filter_context(request)
    context['is_superuser'] = request.user.is_superuser
    return render(request, 'admin/manage_users/_results.html', context)

@login_required
@admin_required
def admin_user_action(request, user_id):
    """
    Handle all user actions via dropdown for Admin
    Cannot perform actions on other admins
    """
    user = get_object_or_404(User, id=user_id)
    
    if user == request.user:
        messages.error(request, 'You cannot perform actions on yourself!')
        return redirect('admin_manage_users')
    
    # Prevent actions on other admins (except superuser can manage all)
    if user.profile.role == 'admin' and not request.user.is_superuser:
        messages.error(request, 'You cannot perform actions on other admin accounts!')
        return redirect('admin_manage_users')
    
    action = request.POST.get('action')
    
    if action == 'approve':
        if user.profile.role == 'contributor' and user.profile.status == 'pending':
            user.profile.status = 'approved'
            user.profile.approved_by = request.user
            user.profile.approved_at = timezone.now()
            user.is_active = True
            user.save()
            user.profile.save()
            messages.success(request, f'✅ {user.email} has been approved!')
        else:
            messages.warning(request, f'{user.email} is not a pending contributor.')
    
    elif action == 'reject':
        if user.profile.role == 'contributor' and user.profile.status == 'pending':
            rejection_reason = request.POST.get('rejection_reason', 'No reason provided')
            user.profile.status = 'rejected'
            user.profile.rejection_reason = rejection_reason
            user.is_active = False
            user.save()
            user.profile.save()
            messages.info(request, f'❌ {user.email} has been rejected.')
        else:
            messages.warning(request, f'{user.email} is not a pending contributor.')
    
    elif action == 'activate':
        user.is_active = True
        user.save()
        messages.success(request, f'✅ {user.email} has been activated!')
    
    elif action == 'deactivate':
        user.is_active = False
        user.save()
        messages.warning(request, f'⛔ {user.email} has been deactivated.')
    
    elif action == 'delete':
        if user.profile.role == 'admin' and not request.user.is_superuser:
            messages.error(request, 'You cannot delete other admin accounts!')
            return redirect('admin_manage_users')
        user_email = user.email
        user.delete()
        messages.success(request, f'✅ {user_email} has been deleted.')
    
    else:
        messages.error(request, 'Invalid action selected.')
    
    return redirect('admin_manage_users')

@login_required
@admin_required
def admin_edit_user(request, user_id):
    """
    Admin view to edit user details - Cannot edit other admins
    """
    user = get_object_or_404(User, id=user_id)
    
    # Prevent editing own account
    if user == request.user:
        messages.error(request, 'You cannot edit your own account!')
        return redirect('admin_manage_users')
    
    # Prevent editing other admins (except superuser)
    if user.profile.role == 'admin' and not request.user.is_superuser:
        messages.error(request, 'You cannot edit other admin accounts!')
        return redirect('admin_manage_users')
    
    if request.method == 'POST':
        first_name = request.POST.get('first_name', '')
        last_name = request.POST.get('last_name', '')
        middle_initial = request.POST.get('middle_initial', '').strip()[:1].upper()
        suffix = request.POST.get('suffix', '')
        email = request.POST.get('email')
        role = request.POST.get('role')
        status = request.POST.get('status')
        affiliation = request.POST.get('affiliation', '')
        affiliation_other = request.POST.get('affiliation_other', '').strip()
        position = request.POST.get('position', '')
        position_other = request.POST.get('position_other', '').strip()

        if affiliation in _SPECIFY_CHOICES and not affiliation_other:
            messages.error(request, 'Please specify your affiliation / organization.')
            return redirect('admin_edit_user', user_id=user.id)
        if position == 'other' and not position_other:
            messages.error(request, 'Please specify your position / specialization.')
            return redirect('admin_edit_user', user_id=user.id)

        user.first_name = first_name
        user.last_name = last_name
        if email:
            user.email = email
        
        user.profile.middle_initial = middle_initial
        user.profile.suffix = suffix
        user.profile.affiliation = _resolve_other(affiliation, affiliation_other)
        user.profile.position = _resolve_other(position, position_other)
        
        if role and role in dict(UserProfile.ROLE_CHOICES):
            if role == 'admin' and not request.user.is_superuser:
                messages.error(request, 'Only superusers can assign admin role!')
                return redirect('admin_manage_users')
            user.profile.role = role
            if role in ['admin', 'curator']:
                user.profile.status = 'approved'
                user.is_active = True
        
        if status and status in dict(UserProfile.STATUS_CHOICES):
            if user.profile.role == 'contributor':
                user.profile.status = status
                if status == 'approved':
                    user.profile.approved_by = request.user
                    user.profile.approved_at = timezone.now()
                    user.is_active = True
                elif status == 'rejected':
                    user.is_active = False
        
        user.save()
        user.profile.save()
        
        # Superuser-only password reset
        if request.user.is_superuser:
            new_password = request.POST.get('new_password', '').strip()
            confirm_password = request.POST.get('confirm_password', '').strip()
            if new_password:
                if len(new_password) < 8:
                    messages.error(request, 'Password must be at least 8 characters.')
                    return redirect('admin_edit_user', user_id=user.id)
                if new_password != confirm_password:
                    messages.error(request, 'Passwords do not match.')
                    return redirect('admin_edit_user', user_id=user.id)
                user.set_password(new_password)
                user.save()
                messages.success(request, f'Password updated for {user.email}.')
        
        messages.success(request, f'User has been updated successfully!')
        return redirect('admin_manage_users')
    
    context = {
        'edit_user': user,
        'role_choices': UserProfile.ROLE_CHOICES if request.user.is_superuser else [c for c in UserProfile.ROLE_CHOICES if c[0] != 'admin'],
        'status_choices': UserProfile.STATUS_CHOICES,
        'affiliation_choices': UserProfile.AFFILIATION_CHOICES,
        'affiliation_values': [c[0] for c in UserProfile.AFFILIATION_CHOICES],
        'position_choices': UserProfile.POSITION_CHOICES,
        'position_values': [c[0] for c in UserProfile.POSITION_CHOICES],
        'is_superuser': request.user.is_superuser,
    }
    
    return render(request, 'admin/manage_users/edit.html', context)

@login_required
@admin_required
def admin_create_user(request):
    """
    Admin view to create users with any role
    Only superusers can create admin accounts
    """
    if request.method == 'POST':
        form = AdminCreateUserForm(request.POST, is_superuser=request.user.is_superuser)
        if form.is_valid():
            # Check if trying to create an admin without superuser privileges
            if form.cleaned_data['role'] == 'admin' and not request.user.is_superuser:
                messages.error(request, 'Only superusers can create admin accounts!')
                return redirect('admin_manage_users')
            
            user = form.save()
            role_display = dict(UserProfile.ROLE_CHOICES).get(form.cleaned_data['role'])
            messages.success(request, f'User created successfully with role: {role_display} (Auto-approved)')
            return redirect('admin_manage_users')
        else:
            error_list = []
            for field, errors in form.errors.items():
                label = form[field].label if field in form.fields else field.replace('_', ' ').title()
                for err in errors:
                    error_list.append(f"{label}: {err}")
            messages.error(request, '\n'.join(error_list) if error_list else 'Please correct the errors below.')
    else:
        form = AdminCreateUserForm(is_superuser=request.user.is_superuser)
    
    context = {
        'form': form,
        'is_superuser': request.user.is_superuser,
    }
    
    return render(request, 'admin/manage_users/create.html', context)

# ==================== CURATOR VIEWS ====================

@login_required
@curator_required
def curator_dashboard(request):
    """Curator dashboard - Overview stats and quick actions"""
    contributors = User.objects.filter(profile__role='contributor')
    total_contributors = contributors.count()
    pending_count = contributors.filter(profile__status='pending').count()
    approved_count = contributors.filter(profile__status='approved').count()
    rejected_count = contributors.filter(profile__status='rejected').count()

    # Assessment stats
    pending_assessments = Assessment.objects.filter(status='submitted').count()
    total_assessments = Assessment.objects.count()
    approved_assessments = Assessment.objects.filter(status='approved').count()
    rejected_assessments = Assessment.objects.filter(status='rejected').count()

    context = {
        'total_contributors': total_contributors,
        'pending_count': pending_count,
        'approved_count': approved_count,
        'rejected_count': rejected_count,
        'pending_assessments': pending_assessments,
        'total_assessments': total_assessments,
        'cov_total': total_assessments,
        'cov_pending': pending_assessments,
        'cov_approved': approved_assessments,
        'cov_rejected': rejected_assessments,
        'filter_provinces': Province.objects.order_by('name').only('id', 'name'),
    }
    return render(request, 'curator/dashboard.html', context)

@login_required
@curator_required
def _curator_manage_contributors_filter_context(request):
    """
    Return the paginated/filtered contributor context shared by the full page and
    the AJAX results partial. Keeps server-side filtering in one place.
    """
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger

    contributors = User.objects.filter(profile__role='contributor').select_related('profile').order_by('-date_joined')

    status_filter = request.GET.get('status', '')
    search_query = request.GET.get('search', '')

    if status_filter:
        contributors = contributors.filter(profile__status=status_filter)
    if search_query:
        contributors = contributors.filter(
            Q(email__icontains=search_query) |
            Q(first_name__icontains=search_query) |
            Q(last_name__icontains=search_query)
        ).distinct()

    filtered_count = contributors.count()

    paginator = Paginator(contributors, 10)
    page = request.GET.get('page', 1)
    try:
        contributors_page = paginator.page(page)
    except PageNotAnInteger:
        contributors_page = paginator.page(1)
    except EmptyPage:
        contributors_page = paginator.page(paginator.num_pages)

    return {
        'contributors': contributors_page,
        'page_obj': contributors_page,
        'filtered_count': filtered_count,
        'status_filter': status_filter,
        'search_query': search_query,
    }


@login_required
@curator_required
def curator_manage_contributors(request):
    """Manage contributors - View, filter, approve, reject"""
    context = _curator_manage_contributors_filter_context(request)

    all_users = User.objects.filter(profile__role='contributor').select_related('profile')
    context.update({
        'total_contributors': all_users.count(),
        'pending_count': all_users.filter(profile__status='pending').count(),
        'approved_count': all_users.filter(profile__status='approved').count(),
        'rejected_count': all_users.filter(profile__status='rejected').count(),
        'status_choices': UserProfile.STATUS_CHOICES,
    })
    return render(request, 'curator/manage_contributors.html', context)


@login_required
@curator_required
def curator_manage_contributors_ajax(request):
    """AJAX: Render only the filtered contributor results (chips, info bar, table, pagination)."""
    context = _curator_manage_contributors_filter_context(request)
    return render(request, 'curator/manage_contributors/_results.html', context)


@login_required
@curator_required
def curator_create_contributor(request):
    """Curator: Create a new contributor account (auto-approved)."""
    from .forms import CuratorCreateContributorForm

    if request.method == 'POST':
        form = CuratorCreateContributorForm(request.POST)
        if form.is_valid():
            user = form.save()
            messages.success(request, f'Contributor created successfully: {user.email} (Auto-approved)')
            return redirect('curator_manage_contributors')
        else:
            error_list = []
            for field, errors in form.errors.items():
                label = form[field].label if field in form.fields else field.replace('_', ' ').title()
                for err in errors:
                    error_list.append(f"{label}: {err}")
            messages.error(request, '\n'.join(error_list) if error_list else 'Please correct the errors below.')
    else:
        form = CuratorCreateContributorForm()

    context = {
        'form': form,
    }
    return render(request, 'curator/create_contributor.html', context)


@login_required
@curator_required
def curator_contributor_action(request, user_id):
    """
    Curator view to handle contributor actions (approve, reject, activate, deactivate)
    """
    user = get_object_or_404(User, id=user_id)
    
    # Only allow actions on contributors
    if user.profile.role != 'contributor':
        messages.warning(request, 'You can only manage contributors!')
        return redirect('curator_dashboard')
    
    if user == request.user:
        messages.error(request, 'You cannot perform actions on yourself!')
        return redirect('curator_dashboard')
    
    action = request.POST.get('action')
    
    if action == 'approve':
        if user.profile.status == 'pending':
            user.profile.status = 'approved'
            user.profile.approved_by = request.user
            user.profile.approved_at = timezone.now()
            user.is_active = True
            user.save()
            user.profile.save()
            messages.success(request, f'✅ {user.email} has been approved!')
        else:
            messages.warning(request, f'{user.email} is not pending approval.')
    
    elif action == 'reject':
        if user.profile.status == 'pending':
            rejection_reason = request.POST.get('rejection_reason', 'No reason provided')
            user.profile.status = 'rejected'
            user.profile.rejection_reason = rejection_reason
            user.is_active = False
            user.save()
            user.profile.save()
            messages.info(request, f'❌ {user.email} has been rejected.')
        else:
            messages.warning(request, f'{user.email} is not pending approval.')
    
    elif action == 'activate':
        user.is_active = True
        user.save()
        messages.success(request, f'✅ {user.email} has been activated!')
    
    elif action == 'deactivate':
        user.is_active = False
        user.save()
        messages.warning(request, f'⛔ {user.email} has been deactivated.')
    
    else:
        messages.error(request, 'Invalid action selected.')
    
    return redirect('curator_manage_contributors')

@login_required
@curator_required
def curator_edit_contributor(request, user_id):
    """
    Curator view to edit contributor details
    """
    user = get_object_or_404(User, id=user_id)
    
    # Only allow editing contributors
    if user.profile.role != 'contributor':
        messages.warning(request, 'You can only edit contributors!')
        return redirect('curator_dashboard')
    
    if user == request.user:
        messages.error(request, 'You cannot edit your own account!')
        return redirect('curator_dashboard')
    
    if request.method == 'POST':
        first_name = request.POST.get('first_name', '')
        last_name = request.POST.get('last_name', '')
        middle_initial = request.POST.get('middle_initial', '').strip()[:1].upper()
        suffix = request.POST.get('suffix', '')
        email = request.POST.get('email')
        status = request.POST.get('status')
        affiliation = request.POST.get('affiliation', '')
        affiliation_other = request.POST.get('affiliation_other', '').strip()
        position = request.POST.get('position', '')
        position_other = request.POST.get('position_other', '').strip()

        if affiliation in _SPECIFY_CHOICES and not affiliation_other:
            messages.error(request, 'Please specify your affiliation / organization.')
            return redirect('curator_edit_contributor', user_id=user.id)
        if position == 'other' and not position_other:
            messages.error(request, 'Please specify your position / specialization.')
            return redirect('curator_edit_contributor', user_id=user.id)

        user.first_name = first_name
        user.last_name = last_name
        if email:
            user.email = email
        user.profile.middle_initial = middle_initial
        user.profile.suffix = suffix
        user.profile.affiliation = _resolve_other(affiliation, affiliation_other)
        user.profile.position = _resolve_other(position, position_other)
        
        if status and status in dict(UserProfile.STATUS_CHOICES):
            user.profile.status = status
            if status == 'approved':
                user.profile.approved_by = request.user
                user.profile.approved_at = timezone.now()
                user.is_active = True
            elif status == 'rejected':
                user.is_active = False
        
        user.save()
        user.profile.save()
        
        messages.success(request, f'Contributor has been updated successfully!')
        return redirect('curator_manage_contributors')
    
    context = {
        'edit_user': user,
        'status_choices': UserProfile.STATUS_CHOICES,
        'affiliation_choices': UserProfile.AFFILIATION_CHOICES,
        'affiliation_values': [c[0] for c in UserProfile.AFFILIATION_CHOICES],
        'position_choices': UserProfile.POSITION_CHOICES,
        'position_values': [c[0] for c in UserProfile.POSITION_CHOICES],
    }
    
    return render(request, 'curator/edit_contributor.html', context)

@login_required
@contributor_required
def contributor_dashboard(request):
    """Contributor dashboard"""
    my_assessments = Assessment.objects.filter(uploaded_by=request.user).order_by('-created_at')[:5]
    total = Assessment.objects.filter(uploaded_by=request.user).count()
    return render(request, 'contributor/dashboard.html', {
        'my_assessments': my_assessments,
        'total_assessments': total,
    })


# ==================== ASSESSMENT UPLOAD VIEWS ====================

def parse_cpc_excel(filepath):
    """
    Parse a CPCe Excel file (one depth).
    Expected format: Sub Category | Major Category | Cover
    Returns (species_list, errors) tuple.
    species_list = [{'sub_category': ..., 'major_category': ..., 'cover': ...}, ...]
    errors = ['error message 1', ...]
    Only returns species with valid (numeric, > 0) cover values.
    """
    import openpyxl
    errors = []
    species_list = []

    try:
        wb = openpyxl.load_workbook(filepath, read_only=True, data_only=True)
    except Exception as e:
        return [], [f'Could not open Excel file: {e}']

    # Find a usable sheet: try preferred names first, then fall back to first sheet
    target_sheet = None
    for name in ['whole'] + [n for n in wb.sheetnames if n.lower().startswith('transect')] + ['Sheet1', 'Sheet']:
        if name in wb.sheetnames:
            target_sheet = name
            break
    if not target_sheet and wb.sheetnames:
        target_sheet = wb.sheetnames[0]

    if not target_sheet:
        wb.close()
        return [], ['No usable sheet found in the Excel file.']

    ws = wb[target_sheet]

    # Read header row to validate columns
    headers = []
    for row in ws.iter_rows(min_row=1, max_row=1, values_only=True):
        headers = [str(h).strip().lower() if h else '' for h in row]
        break

    # Validate required columns exist
    required = ['sub category', 'major category']
    missing = [r for r in required if r not in headers]
    if missing:
        wb.close()
        return [], [f'Missing required columns: {", ".join(missing)} in sheet "{target_sheet}". Your file must have columns: Sub Category, Major Category, Cover']

    # Find column indices
    try:
        sub_idx = headers.index('sub category')
        major_idx = headers.index('major category')
    except ValueError:
        wb.close()
        return [], ['Could not find Sub Category and Major Category columns.']

    mean_idx = None
    for candidate in ['cover', 'mean', 'final mean', 'average', '%average', 'deep', 'shallow']:
        for i, h in enumerate(headers):
            if h == candidate:
                mean_idx = i
                break
        if mean_idx is not None:
            break

    if mean_idx is None:
        if len(headers) >= 3:
            mean_idx = 2
        else:
            wb.close()
            return [], ['No Cover column found. File must have a Cover column (or mean/deep/shallow).']

    # Read data rows
    skipped = 0
    bad_rows = []
    seen = set()
    for row_num, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if not row or len(row) <= max(sub_idx, major_idx, mean_idx):
            continue
        sub_val = row[sub_idx]
        major_val = row[major_idx]
        cover_val = row[mean_idx]

        if not sub_val or not major_val:
            continue
        sub_cat = str(sub_val).strip()
        major_cat = str(major_val).strip()
        if sub_cat.lower() in ('sub category', '') or major_cat.lower() in ('major category', ''):
            continue

        # Validate cover
        cover = None
        try:
            cover = float(cover_val)
        except (TypeError, ValueError):
            bad_rows.append(f'Row {row_num}: "{sub_cat}" has non-numeric cover value')
            skipped += 1
            continue

        if cover <= 0:
            bad_rows.append(f'Row {row_num}: "{sub_cat}" has cover {cover} (must be > 0)')
            skipped += 1
            continue

        # Deduplicate
        key = (sub_cat, major_cat)
        if key in seen:
            continue
        seen.add(key)

        species_list.append({
            'sub_category': sub_cat,
            'major_category': major_cat,
            'cover': round(cover, 2),
        })

    wb.close()

    # Build errors
    if bad_rows:
        errors.append(f'{len(bad_rows)} row(s) skipped (invalid data): ' + '; '.join(bad_rows[:5]))
        if len(bad_rows) > 5:
            errors.append(f'... and {len(bad_rows) - 5} more skipped rows')

    if not species_list:
        if not errors:
            errors.append('No valid sub category data found. File must have rows with Sub Category, Major Category, and a positive numeric Cover value.')
        return [], errors

    return species_list, errors


def save_barangay_transect_coords(assessment):
    """Save transect coordinates from an approved assessment to BarangayTransect records."""
    transects = assessment.transects.all()
    for t in transects:
        # Check if identical coordinates already exist for this barangay
        existing = BarangayTransect.objects.filter(
            barangay=assessment.barangay,
            shallow_start_lat=t.shallow_start_lat,
            shallow_start_lng=t.shallow_start_lng,
            shallow_end_lat=t.shallow_end_lat,
            shallow_end_lng=t.shallow_end_lng,
            deep_start_lat=t.deep_start_lat,
            deep_start_lng=t.deep_start_lng,
            deep_end_lat=t.deep_end_lat,
            deep_end_lng=t.deep_end_lng,
        ).first()
        if existing:
            # Update source/assessment reference if needed
            if existing.source != 'manual':
                existing.assessment = assessment
                existing.save()
        else:
            BarangayTransect.objects.create(
                barangay=assessment.barangay,
                shallow_start_lat=t.shallow_start_lat,
                shallow_start_lng=t.shallow_start_lng,
                shallow_end_lat=t.shallow_end_lat,
                shallow_end_lng=t.shallow_end_lng,
                deep_start_lat=t.deep_start_lat,
                deep_start_lng=t.deep_start_lng,
                deep_end_lat=t.deep_end_lat,
                deep_end_lng=t.deep_end_lng,
                source='assessment',
                assessment=assessment,
            )


def cleanup_barangay_transect_coords(assessment):
    """Remove BarangayTransect records from this assessment, but keep if another approved assessment uses them."""
    records = BarangayTransect.objects.filter(assessment=assessment, source='assessment')
    for rec in records:
        # Check if another approved assessment references this same barangay with identical coordinates
        other_uses = BarangayTransect.objects.filter(
            barangay=rec.barangay,
            source='assessment',
            shallow_start_lat=rec.shallow_start_lat,
            shallow_start_lng=rec.shallow_start_lng,
            shallow_end_lat=rec.shallow_end_lat,
            shallow_end_lng=rec.shallow_end_lng,
            deep_start_lat=rec.deep_start_lat,
            deep_start_lng=rec.deep_start_lng,
            deep_end_lat=rec.deep_end_lat,
            deep_end_lng=rec.deep_end_lng,
        ).exclude(assessment=assessment).filter(assessment__isnull=False, assessment__status='approved').exists()
        if other_uses:
            # Another approved assessment uses these coords — just detach
            rec.assessment = None
            rec.save(update_fields=['assessment'])
        else:
            rec.delete()


def reference_used_in_any_assessment(btc):
    """Return True if a BarangayTransect reference's exact coordinates were used
    in any assessment (any status) for the same barangay."""
    return Transect.objects.filter(
        assessment__barangay=btc.barangay,
        shallow_start_lat=btc.shallow_start_lat,
        shallow_start_lng=btc.shallow_start_lng,
        shallow_end_lat=btc.shallow_end_lat,
        shallow_end_lng=btc.shallow_end_lng,
        deep_start_lat=btc.deep_start_lat,
        deep_start_lng=btc.deep_start_lng,
        deep_end_lat=btc.deep_end_lat,
        deep_end_lng=btc.deep_end_lng,
    ).exists()


def _resolve_species_alias(sub_category, major_category, before=None):
    """Return the alias row for a former species name, if one exists.

    When ``before`` is given (an assessment's creation time), only aliases
    created at or after that time are considered. This limits renames to
    assessments that were already uploaded before the rename; later uploads
    using a stale name are treated as new.
    """
    aliases = SpeciesAlias.objects.select_related('species').filter(
        sub_category=sub_category.strip().upper(),
        major_category=major_category.strip().upper(),
    )
    if before is not None:
        aliases = aliases.filter(created_at__gte=before)
    return aliases.first()


def _clear_species_aliases(sub_category, major_category):
    """Remove aliases for a name that is now a real Species name."""
    return SpeciesAlias.objects.filter(
        sub_category=sub_category.strip().upper(),
        major_category=major_category.strip().upper(),
    ).delete()


def _record_species_rename(species, old_sub_category, old_major_category):
    """Remember a Species' former name so pending Excel uploads still match."""
    old_sub = old_sub_category.strip().upper()
    old_major = old_major_category.strip().upper()
    if (
        old_sub == species.sub_category.strip().upper()
        and old_major == species.major_category.strip().upper()
    ):
        return
    SpeciesAlias.objects.update_or_create(
        sub_category=old_sub,
        major_category=old_major,
        defaults={'species': species},
    )


def get_or_create_species(sub_category, major_category, source=None, assessment=None):
    """
    Case-insensitive get_or_create for Species.
    Normalizes both fields to UPPER CASE to prevent duplicates like
    'Acroporidae' vs 'ACROPORIDAE'.
    Former names recorded in SpeciesAlias resolve to the renamed species only
    when the assessment existed before the rename.
    Returns (species, created).
    """
    sub_norm = sub_category.strip().upper()
    major_norm = major_category.strip().upper()
    defaults = {}
    if source:
        defaults['source'] = source
    species = Species.objects.filter(
        sub_category__iexact=sub_norm, major_category__iexact=major_norm
    ).first()
    if species:
        return species, False
    alias = _resolve_species_alias(
        sub_norm, major_norm,
        before=getattr(assessment, 'created_at', None),
    )
    if alias:
        return alias.species, False
    return Species.objects.get_or_create(
        sub_category=sub_norm,
        major_category=major_norm,
        defaults=defaults,
    )


def compute_overall_coral_cover(assessment):
    """
    Recompute and save overall_coral_cover (and condition) for an assessment.

    Coral cover is the SUM of the per-species cover percentages (each species is a
    mutually-exclusive share of the sampled points), averaged across the shallow and
    deep zones, then averaged across transects so each transect weighs equally.
    """
    transect_covers = []
    for transect in assessment.transects.all():
        shallow_total = Decimal('0')
        deep_total = Decimal('0')
        has_shallow = False
        has_deep = False
        for depth, cover in TransectSpecies.objects.filter(transect=transect).values_list('depth', 'cover'):
            if depth == 'shallow':
                shallow_total += Decimal(str(cover))
                has_shallow = True
            else:
                deep_total += Decimal(str(cover))
                has_deep = True

        if has_shallow and has_deep:
            transect_covers.append((shallow_total + deep_total) / 2)
        elif has_shallow:
            transect_covers.append(shallow_total)
        elif has_deep:
            transect_covers.append(deep_total)

    if transect_covers:
        assessment.overall_coral_cover = sum(transect_covers) / len(transect_covers)
        assessment.compute_condition()
    else:
        assessment.overall_coral_cover = None
        assessment.condition = None
    assessment.save(update_fields=['overall_coral_cover', 'condition'])
    return assessment.overall_coral_cover


def populate_species_from_excel(assessment):
    """
    Parse Excel files for all transects in an assessment and create Species + TransectSpecies records.
    Called when an assessment is approved.

    A species that appears at one depth but is absent from the other is recorded with
    cover = 0 at the missing depth (0 is treated as real data), so the overall coral
    cover average reflects both shallow and deep equally.
    """
    transects = assessment.transects.all()
    created_count = 0

    for transect in transects:
        shallow_map = {}
        deep_map = {}

        has_shallow = bool(transect.shallow_excel and os.path.exists(transect.shallow_excel.path))
        has_deep = bool(transect.deep_excel and os.path.exists(transect.deep_excel.path))

        if has_shallow:
            species_list, _ = parse_cpc_excel(transect.shallow_excel.path)
            for sp in species_list:
                cover = sp.get('cover', 0)
                if not cover or cover <= 0:
                    continue
                key = (sp['sub_category'].strip().lower(), sp['major_category'].strip().lower())
                shallow_map[key] = sp

        if has_deep:
            species_list, _ = parse_cpc_excel(transect.deep_excel.path)
            for sp in species_list:
                cover = sp.get('cover', 0)
                if not cover or cover <= 0:
                    continue
                key = (sp['sub_category'].strip().lower(), sp['major_category'].strip().lower())
                deep_map[key] = sp

        # Union of species observed in either depth.
        all_keys = set(shallow_map) | set(deep_map)
        both_depths = has_shallow and has_deep

        for key in all_keys:
            ref = shallow_map.get(key) or deep_map.get(key)
            species, _ = get_or_create_species(
                ref['sub_category'], ref['major_category'],
                source=Species.SOURCE_ASSESSMENT, assessment=assessment,
            )

            # Shallow record (0 when the species was not recorded at this depth)
            if key in shallow_map:
                TransectSpecies.objects.create(
                    transect=transect, species=species, depth='shallow',
                    cover=shallow_map[key]['cover'],
                )
                created_count += 1
            elif both_depths:
                TransectSpecies.objects.create(
                    transect=transect, species=species, depth='shallow', cover=0,
                )
                created_count += 1

            # Deep record (0 when the species was not recorded at this depth)
            if key in deep_map:
                TransectSpecies.objects.create(
                    transect=transect, species=species, depth='deep',
                    cover=deep_map[key]['cover'],
                )
                created_count += 1
            elif both_depths:
                TransectSpecies.objects.create(
                    transect=transect, species=species, depth='deep', cover=0,
                )
                created_count += 1

    compute_overall_coral_cover(assessment)

    return created_count


def check_duplicate_species(species_list, depth, pending_transects, barangay_id=None, assessment_id=None):
    """
    Check for duplicate species data.
    1. Within same assessment (other transects in session).
    2. Against previous assessments in DB (any barangay for exact, same barangay for partial).
    Returns list of warning strings.
    """
    if not species_list:
        return []

    warnings = []
    species_set = {(sp['sub_category'].lower(), sp['major_category'].lower(), round(sp['cover'], 2)) for sp in species_list}

    # 1. Check against other transects in the same assessment session
    for t in pending_transects:
        existing_key = f'shallow' if depth == 'shallow' else 'deep'
        other_key = f'deep' if depth == 'shallow' else 'shallow'
        existing_species = t.get(f'{existing_key}_species', [])
        if not existing_species:
            continue
        other_set = {(sp['sub_category'].lower(), sp['major_category'].lower(), round(sp['cover'], 2)) for sp in existing_species}
        overlap = species_set & other_set
        if len(overlap) == len(species_set) and len(species_set) == len(other_set) and len(species_set) > 0:
            warnings.append(
                f'Duplicate detected: This {depth} file has the exact same {len(species_set)} sub categories with identical cover values as Transect {t["transect_number"]} ({existing_key}).'
            )
        elif len(overlap) > 0:
            warnings.append(
                f'{len(overlap)} of {len(species_set)} sub categories match exactly with Transect {t["transect_number"]} ({existing_key}) (same sub categories + cover).'
            )

    # 2. Check against previous assessments in DB
    # Check same barangay first, then other barangays
    if barangay_id:
        same_barangay = Assessment.objects.filter(
            barangay_id=barangay_id,
            status='approved',
        ).exclude(id=assessment_id or 0).order_by('-created_at')[:10]
    else:
        same_barangay = Assessment.objects.none()

    other_barangay = Assessment.objects.filter(
        status='approved',
    ).exclude(barangay_id=barangay_id).order_by('-created_at')[:10]

    checked_ids = set()

    for assessment in list(same_barangay) + list(other_barangay):
        if assessment.id in checked_ids:
            continue
        checked_ids.add(assessment.id)

        db_species = TransectSpecies.objects.filter(
            transect__assessment=assessment,
            depth=depth,
        ).select_related('species').values_list(
            'species__sub_category', 'species__major_category', 'cover'
        )
        db_set = {(s[0].lower(), s[1].lower(), round(float(s[2]), 2)) for s in db_species}
        if not db_set:
            continue

        overlap = species_set & db_set
        total = max(len(species_set), len(db_set))
        if total == 0:
            continue

        match_pct = (len(overlap) / total) * 100
        location = f'{assessment.barangay}, {assessment.municipality}'
        if match_pct == 100 and len(species_set) == len(db_set):
            if assessment.barangay_id == int(barangay_id) if barangay_id else False:
                warnings.append(
                    f'EXACT DUPLICATE: This {depth} file matches 100% ({len(species_set)} sub categories) with a previous assessment '
                    f'({location}, {assessment.assessment_date}).'
                )
            else:
                warnings.append(
                    f'EXACT DUPLICATE: This {depth} file matches 100% ({len(species_set)} sub categories) with a previous assessment '
                    f'at different location ({location}, {assessment.assessment_date}).'
                )
        elif match_pct > 75:
            warnings.append(
                f'High similarity ({match_pct:.0f}%) with a previous assessment '
                f'({location}, {assessment.assessment_date}): {len(overlap)}/{total} sub categories match exactly.'
            )
        elif match_pct > 50:
            warnings.append(
                f'{match_pct:.0f}% similarity with a previous assessment '
                f'({location}, {assessment.assessment_date}): {len(overlap)}/{total} sub categories match.'
            )

    return warnings


def get_review_warnings(all_species, assessment):
    """
    Generate all review warnings for admin/curator confirm_approval pages.
    Returns (duplicate_warnings, within_warnings, new_species, unique_new).
    """
    from collections import defaultdict

    # Resolve former names so renamed species are compared canonically.
    current_names = {
        (sub.lower(), major.lower())
        for sub, major in Species.objects.values_list('sub_category', 'major_category')
    }
    alias_targets = {
        (a.sub_category.lower(), a.major_category.lower()): (
            a.species.sub_category.lower(), a.species.major_category.lower()
        )
        for a in SpeciesAlias.objects.select_related('species').filter(
            created_at__gte=assessment.created_at
        )
    }

    def canonical_key(sub_category, major_category):
        key = (sub_category.lower(), major_category.lower())
        return alias_targets.get(key, key)

    # Build per-depth species sets
    depth_species = defaultdict(set)
    for sp in all_species:
        sub, major = canonical_key(sp['sub_category'], sp['major_category'])
        key = (sub, major, round(sp['cover'], 2))
        depth_species[sp['depth'].lower()].add(key)
        raw_key = (sp['sub_category'].lower(), sp['major_category'].lower())
        sp['is_new'] = raw_key not in current_names and raw_key not in alias_targets

    # 1. Within-assessment duplicates (shallow vs deep same transect)
    within_warnings = []
    for sp in all_species:
        sub, major = canonical_key(sp['sub_category'], sp['major_category'])
        sp['_key'] = (sub, major, round(sp['cover'], 2))
    by_transect = defaultdict(list)
    for sp in all_species:
        by_transect[sp['transect']].append(sp)
    for tnum, t_species in by_transect.items():
        shallow = {s['_key'] for s in t_species if s['depth'].lower() == 'shallow'}
        deep = {s['_key'] for s in t_species if s['depth'].lower() == 'deep'}
        if shallow and deep:
            overlap = shallow & deep
            if len(overlap) == len(shallow) and len(overlap) == len(deep) and len(overlap) > 0:
                within_warnings.append({
                    'message': f'Transect {tnum}: Shallow and Deep files have the exact same {len(overlap)} sub categories with identical cover values.',
                    'severity': 'exact',
                    'overlap_count': len(overlap),
                    'total': len(overlap),
                    'transect_number': tnum,
                    'location': f'{assessment.barangay.name}, {assessment.municipality.name}, {assessment.municipality.province.name}',
                    'date': assessment.assessment_date,
                })
            elif len(overlap) > 0:
                within_warnings.append({
                    'message': f'Transect {tnum}: {len(overlap)} of {max(len(shallow), len(deep))} sub categories are identical between Shallow and Deep.',
                    'severity': 'high',
                    'overlap_count': len(overlap),
                    'total': max(len(shallow), len(deep)),
                    'transect_number': tnum,
                    'location': f'{assessment.barangay.name}, {assessment.municipality.name}, {assessment.municipality.province.name}',
                    'date': assessment.assessment_date,
                })

    # 2. Duplicate against approved assessments (same barangay)
    current_set = {sp['_key'] for sp in all_species}
    duplicate_warnings = []
    if current_set:
        same_barangay = Assessment.objects.filter(
            barangay=assessment.barangay, status='approved'
        ).exclude(id=assessment.id).order_by('-assessment_date')[:10]
        other_barangay = Assessment.objects.filter(
            status='approved'
        ).exclude(barangay=assessment.barangay).order_by('-assessment_date')[:10]

        for other in list(same_barangay) + list(other_barangay):
            other_species = TransectSpecies.objects.filter(
                transect__assessment=other
            ).select_related('species')
            other_set = {(ts.species.sub_category.lower(), ts.species.major_category.lower(), round(float(ts.cover), 2)) for ts in other_species}
            if not other_set:
                continue
            overlap = current_set & other_set
            total = max(len(current_set), len(other_set))
            if total == 0:
                continue
            match_pct = (len(overlap) / total) * 100
            if match_pct < 50:
                continue
            is_same = other.barangay_id == assessment.barangay_id
            if match_pct == 100 and len(current_set) == len(other_set):
                severity = 'exact'
            elif match_pct > 75:
                severity = 'high'
            else:
                severity = 'moderate'
            duplicate_warnings.append({
                'assessment': other,
                'match_count': len(overlap),
                'total': total,
                'match_pct': round(match_pct, 1),
                'is_exact': severity == 'exact',
                'severity': severity,
                'location_type': 'same_barangay' if is_same else 'other_barangay',
                'overlap_species': list(overlap)[:5],
            })

    # Sort: exact first, then high, then moderate; same_barangay before other
    severity_order = {'exact': 0, 'high': 1, 'moderate': 2}
    type_order = {'same_barangay': 0, 'other_barangay': 1}
    duplicate_warnings.sort(key=lambda w: (severity_order.get(w['severity'], 3), type_order.get(w['location_type'], 2)))

    # 3. New species
    seen = set()
    unique_new = []
    for sp in all_species:
        if sp['is_new']:
            key = (sp['sub_category'].lower(), sp['major_category'].lower())
            if key not in seen:
                seen.add(key)
                unique_new.append(sp)

    return duplicate_warnings, within_warnings, unique_new


def validate_species_list(species_items):
    """
    Cross-check a list of (sub_category, major_category) tuples against the DB.
    Returns list of validation dicts.
    """
    import re
    existing_qs = Species.objects.all()
    existing_map = {(s.sub_category.lower(), s.major_category.lower()): s for s in existing_qs}

    results = []
    seen = set()
    for sub_cat, major_cat in species_items:
        key = (sub_cat.lower(), major_cat.lower())
        if key in seen:
            continue
        seen.add(key)

        exact = existing_map.get(key)
        if exact:
            results.append({
                'sub_category': sub_cat,
                'major_category': major_cat,
                'status': 'existing',
                'matched_species_id': exact.id,
            })
            continue

        clean_name = re.sub(r'\s*\([^)]*\)\s*$', '', sub_cat).strip().lower()
        similar = None
        for s in existing_qs:
            db_clean = re.sub(r'\s*\([^)]*\)\s*$', '', s.sub_category).strip().lower()
            if db_clean == clean_name:
                similar = s
                break
        results.append({
            'sub_category': sub_cat,
            'major_category': major_cat,
            'status': 'new' if not similar else 'similar',
            'suggested_match': similar.id if similar else None,
            'suggested_name': (
                f"{similar.display_sub_category} ({similar.display_major_category})"
                if similar else None
            ),
        })
    return results


@login_required
@contributor_required
def upload_assessment(request):
    """Step 1: Assessment info + thesis PDF + images."""
    pending = request.session.get('pending_assessment')

    if request.method != 'POST':
        # Build image info list with preview URLs
        image_info = []
        if pending:
            tmp_dir_name = os.path.basename(pending.get('tmp_dir', ''))
            for img_path in pending.get('image_tmps', []):
                # Get relative path from tmp_dir
                rel_path = os.path.relpath(img_path, pending['tmp_dir'])
                url = f'/api/temp-file/{tmp_dir_name}/{rel_path}'
                name = os.path.basename(img_path)
                image_info.append({'url': url, 'path': rel_path, 'name': name})

        thesis_url = None
        if pending and pending.get('thesis_tmp'):
            tmp_dir_name = os.path.basename(pending.get('tmp_dir', ''))
            thesis_url = f'/api/temp-file/{tmp_dir_name}/thesis.pdf'

        return render(request, 'contributor/upload_assessment.html', {
            'provinces': Province.objects.all().order_by('name'),
            'custom_methodologies': CustomMethodology.objects.all(),
            'methodology_choices': Assessment.METHODOLOGY_CHOICES,
            'pending': pending,
            'has_thesis': bool(pending and pending.get('thesis_tmp')),
            'thesis_url': thesis_url,
            'image_info': image_info,
        })

    municipality_id = request.POST.get('municipality')
    barangay_id = request.POST.get('barangay')
    assessment_date = request.POST.get('assessment_date')
    methodology = request.POST.get('methodology', 'photo_quadrat')
    methodology_other = request.POST.get('methodology_other', '').strip()
    is_custom_methodology = False
    if methodology == 'other':
        if not methodology_other:
            messages.error(request, 'Please specify the methodology name.')
            return redirect('upload_assessment')
        methodology = methodology_other
        is_custom_methodology = True

    if not all([municipality_id, barangay_id, assessment_date]):
        messages.error(request, 'Please fill in all required fields.')
        return redirect('upload_assessment')

    # Save files to temp dir, or keep existing files from session
    import tempfile, shutil

    thesis_pdf = request.FILES.get('thesis_pdf')
    # Validate thesis PDF
    if thesis_pdf:
        if thesis_pdf.size > 20 * 1024 * 1024:
            messages.error(request, 'Thesis PDF must be under 20 MB.')
            return redirect('upload_assessment')
        if not thesis_pdf.name.lower().endswith('.pdf'):
            messages.error(request, 'Thesis file must be a PDF.')
            return redirect('upload_assessment')
        header = thesis_pdf.read(5)
        thesis_pdf.seek(0)
        if not header.startswith(b'%PDF'):
            messages.error(request, 'Uploaded thesis is not a valid PDF file.')
            return redirect('upload_assessment')
    images = request.FILES.getlist('images')
    # Validate images
    for img in images:
        if img.size > 10 * 1024 * 1024:
            messages.error(request, f'Image "{img.name}" must be under 10 MB.')
            return redirect('upload_assessment')
        if not img.content_type.startswith('image/'):
            messages.error(request, f'File "{img.name}" is not a valid image.')
            return redirect('upload_assessment')

    existing_tmp_dir = pending.get('tmp_dir') if pending else None
    existing_thesis = pending.get('thesis_tmp') if pending else None
    existing_images = pending.get('image_tmps') if pending else []

    if thesis_pdf or images:
        # New files uploaded — create fresh temp dir
        tmp_dir = tempfile.mkdtemp()

        thesis_tmp = None
        if thesis_pdf:
            thesis_tmp = os.path.join(tmp_dir, 'thesis.pdf')
            with open(thesis_tmp, 'wb') as f:
                for chunk in thesis_pdf.chunks():
                    f.write(chunk)

        image_tmps = []
        if images:
            img_dir = os.path.join(tmp_dir, 'images')
            os.makedirs(img_dir)
            for idx, img in enumerate(images):
                p = os.path.join(img_dir, f'image_{idx}{os.path.splitext(img.name)[1]}')
                with open(p, 'wb') as f:
                    for chunk in img.chunks():
                        f.write(chunk)
                image_tmps.append(p)

        # Clean old temp dir if different
        if existing_tmp_dir and existing_tmp_dir != tmp_dir and os.path.isdir(existing_tmp_dir):
            shutil.rmtree(existing_tmp_dir, ignore_errors=True)
    else:
        # No new files — keep existing from session, minus any removed
        tmp_dir = existing_tmp_dir
        thesis_tmp = existing_thesis
        removed = [p for p in request.POST.get('removed_images', '').split(',') if p.strip()]
        image_tmps = [p for p in existing_images if os.path.basename(p) not in removed and p not in removed]

    # Validate images are present
    if not image_tmps:
        messages.error(request, 'Please upload at least one assessment photo.')
        return redirect('upload_assessment')

    municipality = get_object_or_404(Municipality, id=municipality_id)
    barangay = get_object_or_404(Barangay, id=barangay_id, municipality=municipality)

    request.session['pending_assessment'] = {
        'municipality_id': municipality_id,
        'barangay_id': barangay_id,
        'municipality_name': str(municipality),
        'barangay_name': str(barangay),
        'province_name': municipality.province.name,
        'assessment_date': assessment_date,
        'methodology': methodology,
        'is_custom_methodology': is_custom_methodology,
        'description': request.POST.get('description', '').strip(),
        'contributor_ids': [x.strip() for x in request.POST.get('contributors', '').split(',') if x.strip()],
        'contributor_names': request.POST.get('contributor_names', ''),
        'tmp_dir': tmp_dir,
        'thesis_tmp': thesis_tmp,
        'image_tmps': image_tmps,
        'transects': pending.get('transects', []) if pending else [],
    }

    return redirect('add_transect')


@login_required
@contributor_required
def add_transect(request):
    """Step 2: Add transects. Each has shallow (lat/lng + excel) and deep (lat/lng + excel)."""
    pending = request.session.get('pending_assessment')
    if not pending:
        messages.error(request, 'Session expired. Please start again.')
        return redirect('upload_assessment')

    if request.method == 'POST':
        action = request.POST.get('action', 'add')

        if action == 'add':
            # Parse shallow excel
            shallow_file = request.FILES.get('shallow_excel')
            deep_file = request.FILES.get('deep_excel')
            # Validate Excel files
            for f in [shallow_file, deep_file]:
                if f is None:
                    continue
                if f.size > 5 * 1024 * 1024:
                    messages.error(request, f'Excel file "{f.name}" must be under 5 MB.')
                    return redirect('add_transect')
                if not f.name.lower().endswith(('.xlsx', '.xls')):
                    messages.error(request, f'File "{f.name}" is not a valid Excel file.')
                    return redirect('add_transect')
            shallow_start_lat = request.POST.get('shallow_start_lat')
            shallow_start_lng = request.POST.get('shallow_start_lng')
            shallow_end_lat = request.POST.get('shallow_end_lat')
            shallow_end_lng = request.POST.get('shallow_end_lng')
            deep_start_lat = request.POST.get('deep_start_lat')
            deep_start_lng = request.POST.get('deep_start_lng')
            deep_end_lat = request.POST.get('deep_end_lat')
            deep_end_lng = request.POST.get('deep_end_lng')
            shallow_depth = (request.POST.get('shallow_depth') or '').strip()
            deep_depth = (request.POST.get('deep_depth') or '').strip()

            if not shallow_file or not deep_file:
                messages.error(request, 'Both shallow and deep Excel files are required.')
                request.session['pending_transect'] = {
                    'shallow_start_lat': shallow_start_lat, 'shallow_start_lng': shallow_start_lng,
                    'shallow_end_lat': shallow_end_lat, 'shallow_end_lng': shallow_end_lng,
                    'deep_start_lat': deep_start_lat, 'deep_start_lng': deep_start_lng,
                    'deep_end_lat': deep_end_lat, 'deep_end_lng': deep_end_lng, 'shallow_depth': shallow_depth, 'deep_depth': deep_depth,
                }
                return redirect('add_transect')

            # Validate all 8 coordinate fields
            coord_fields = [
                ('shallow_start_lat', shallow_start_lat, -90, 90),
                ('shallow_start_lng', shallow_start_lng, -180, 180),
                ('shallow_end_lat', shallow_end_lat, -90, 90),
                ('shallow_end_lng', shallow_end_lng, -180, 180),
                ('deep_start_lat', deep_start_lat, -90, 90),
                ('deep_start_lng', deep_start_lng, -180, 180),
                ('deep_end_lat', deep_end_lat, -90, 90),
                ('deep_end_lng', deep_end_lng, -180, 180),
            ]
            coord_errors = []
            for field_name, val, min_val, max_val in coord_fields:
                label = field_name.replace('_', ' ').title()
                if not val or val.strip() == '':
                    coord_errors.append(f'{label} is required.')
                else:
                    try:
                        num = float(val)
                        if num < min_val or num > max_val:
                            coord_errors.append(f'{label} must be between {min_val} and {max_val}.')
                    except (TypeError, ValueError):
                        coord_errors.append(f'{label} must be a valid number.')
            if coord_errors:
                messages.error(request, 'Invalid coordinates. ' + ' '.join(coord_errors))
                request.session['pending_transect'] = {
                    'shallow_start_lat': shallow_start_lat, 'shallow_start_lng': shallow_start_lng,
                    'shallow_end_lat': shallow_end_lat, 'shallow_end_lng': shallow_end_lng,
                    'deep_start_lat': deep_start_lat, 'deep_start_lng': deep_start_lng,
                    'deep_end_lat': deep_end_lat, 'deep_end_lng': deep_end_lng, 'shallow_depth': shallow_depth, 'deep_depth': deep_depth,
                }
                return redirect('add_transect')

            # Validate optional estimated depths (meters) - must be positive numbers if provided
            depth_errors = []
            for label, val in (('Shallow depth', shallow_depth), ('Deep depth', deep_depth)):
                if val and val.strip() != '':
                    try:
                        num = float(val)
                        if num <= 0 or num > 500:
                            depth_errors.append(f'{label} must be between 0 and 500 meters.')
                    except (TypeError, ValueError):
                        depth_errors.append(f'{label} must be a valid number.')
            if depth_errors:
                messages.error(request, ' '.join(depth_errors))
                request.session['pending_transect'] = {
                    'shallow_start_lat': shallow_start_lat, 'shallow_start_lng': shallow_start_lng,
                    'shallow_end_lat': shallow_end_lat, 'shallow_end_lng': shallow_end_lng,
                    'deep_start_lat': deep_start_lat, 'deep_start_lng': deep_start_lng,
                    'deep_end_lat': deep_end_lat, 'deep_end_lng': deep_end_lng, 'shallow_depth': shallow_depth, 'deep_depth': deep_depth,
                }
                return redirect('add_transect')

            import os
            tmp_dir = pending['tmp_dir']
            t_num = len(pending['transects']) + 1
            transect_info = {
                'transect_number': t_num,
                'shallow_start_lat': shallow_start_lat,
                'shallow_start_lng': shallow_start_lng,
                'shallow_end_lat': shallow_end_lat,
                'shallow_end_lng': shallow_end_lng,
                'deep_start_lat': deep_start_lat,
                'deep_start_lng': deep_start_lng,
                'deep_end_lat': deep_end_lat,
                'deep_end_lng': deep_end_lng,
                'shallow_depth': shallow_depth,
                'deep_depth': deep_depth,
                'shallow_species': [],
                'deep_species': [],
            }

            # Parse shallow excel
            ext = os.path.splitext(shallow_file.name)[1]
            shallow_path = os.path.join(tmp_dir, f't{t_num}_shallow{ext}')
            with open(shallow_path, 'wb') as f:
                for chunk in shallow_file.chunks():
                    f.write(chunk)
            shallow_errors = []
            try:
                species, parse_errors = parse_cpc_excel(shallow_path)
                shallow_errors = parse_errors
                if species:
                    for _sp in species:
                        _sp['display_sub_category'] = Species._sentence_case(_sp['sub_category'])
                        _sp['display_major_category'] = Species._sentence_case(_sp['major_category'])
                    transect_info['shallow_species'] = species
                    transect_info['shallow_filename'] = shallow_file.name
            except Exception as e:
                shallow_errors.append(str(e))

            # Parse deep excel
            ext = os.path.splitext(deep_file.name)[1]
            deep_path = os.path.join(tmp_dir, f't{t_num}_deep{ext}')
            with open(deep_path, 'wb') as f:
                for chunk in deep_file.chunks():
                    f.write(chunk)
            deep_errors = []
            try:
                species, parse_errors = parse_cpc_excel(deep_path)
                deep_errors = parse_errors
                if species:
                    for _sp in species:
                        _sp['display_sub_category'] = Species._sentence_case(_sp['sub_category'])
                        _sp['display_major_category'] = Species._sentence_case(_sp['major_category'])
                    transect_info['deep_species'] = species
                    transect_info['deep_filename'] = deep_file.name
            except Exception as e:
                deep_errors.append(str(e))

            # Single consolidated error if anything failed
            file_errors = []
            if not transect_info['shallow_species']:
                if shallow_errors:
                    file_errors.append(f"Shallow file: {'; '.join(shallow_errors)}")
                else:
                    file_errors.append("Shallow Excel has no valid sub category data")
            if not transect_info['deep_species']:
                if deep_errors:
                    file_errors.append(f"Deep file: {'; '.join(deep_errors)}")
                else:
                    file_errors.append("Deep Excel has no valid sub category data")

            if file_errors:
                messages.error(request, 'Invalid Excel file(s). ' + ' | '.join(file_errors) + '. Please check the format (Sub Category, Major Category, Cover).')
                request.session['pending_transect'] = {
                    'shallow_start_lat': shallow_start_lat, 'shallow_start_lng': shallow_start_lng,
                    'shallow_end_lat': shallow_end_lat, 'shallow_end_lng': shallow_end_lng,
                    'deep_start_lat': deep_start_lat, 'deep_start_lng': deep_start_lng,
                    'deep_end_lat': deep_end_lat, 'deep_end_lng': deep_end_lng, 'shallow_depth': shallow_depth, 'deep_depth': deep_depth,
                }
                return redirect('add_transect')

            # Check for duplicates
            dup_warnings = []
            if transect_info['shallow_species']:
                dup_warnings.extend(
                    check_duplicate_species(transect_info['shallow_species'], 'shallow', pending['transects'], barangay_id=pending.get('barangay_id'))
                )
            if transect_info['deep_species']:
                dup_warnings.extend(
                    check_duplicate_species(transect_info['deep_species'], 'deep', pending['transects'], barangay_id=pending.get('barangay_id'))
                )

            if dup_warnings:
                request.session['pending_dup_transect'] = transect_info
                request.session['dup_warnings'] = dup_warnings
                return redirect('confirm_duplicate')

            pending['transects'].append(transect_info)
            request.session['pending_assessment'] = pending
            request.session.pop('pending_transect', None)
            if dup_warnings:
                request.session['dup_warnings_shown'] = True
            messages.success(request, f'Transect {t_num} added. Add another or proceed to preview.')
            return redirect('add_transect')

        elif action == 'remove':
            idx = int(request.POST.get('index', 0))
            if 0 <= idx < len(pending['transects']):
                pending['transects'].pop(idx)
                # Re-number
                for i, t in enumerate(pending['transects'], 1):
                    t['transect_number'] = i
                request.session['pending_assessment'] = pending
            request.session.pop('pending_transect', None)
            return redirect('add_transect')

        elif action == 'preview':
            if not pending['transects']:
                messages.error(request, 'Add at least one transect before previewing.')
                return redirect('add_transect')
            return redirect('preview_assessment')

    # GET: show form with existing transects
    barangay = None
    if pending.get('barangay_id'):
        barangay = Barangay.objects.filter(id=pending['barangay_id']).first()
    return render(request, 'contributor/add_transect.html', {
        'pending': pending,
        'transects': pending['transects'],
        'municipalities': Municipality.objects.all(),
        'pending_transect': request.session.get('pending_transect', {}),
        'barangay': barangay,
        'barangay_boundary': (barangay.boundary if barangay else None),
    })


@login_required
@contributor_required
def confirm_duplicate(request):
    """Step 2b: Show duplicate warning and let user decide to proceed or cancel."""
    pending = request.session.get('pending_assessment')
    dup_transect = request.session.get('pending_dup_transect')
    dup_warnings = request.session.get('dup_warnings', [])

    if not pending or not dup_transect:
        messages.error(request, 'Session expired. Please start again.')
        return redirect('upload_assessment')

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'proceed':
            pending['transects'].append(dup_transect)
            request.session['pending_assessment'] = pending
            del request.session['pending_dup_transect']
            del request.session['dup_warnings']
            messages.success(request, f'Transect {dup_transect["transect_number"]} added despite duplicate warnings.')
            return redirect('add_transect')
        else:
            del request.session['pending_dup_transect']
            del request.session['dup_warnings']
            messages.info(request, 'Transect discarded. No changes were made.')
            return redirect('add_transect')

    t = dup_transect
    species_count = len(t.get('shallow_species', [])) + len(t.get('deep_species', []))

    return render(request, 'contributor/confirm_duplicate.html', {
        'transect': t,
        'dup_warnings': dup_warnings,
        'species_count': species_count,
        'pending': pending,
    })


@login_required
@contributor_required
def preview_assessment(request):
    """Step 3: Show all parsed species, validate, let user confirm."""
    pending = request.session.get('pending_assessment')
    if not pending:
        messages.error(request, 'Session expired. Please start again.')
        return redirect('upload_assessment')

    # Collect all unique species across all transects and depths
    all_species = []
    for t in pending['transects']:
        for sp in t.get('shallow_species', []):
            all_species.append((sp['sub_category'], sp['major_category']))
        for sp in t.get('deep_species', []):
            all_species.append((sp['sub_category'], sp['major_category']))

    species_validation = validate_species_list(all_species)
    for _sv in species_validation:
        _sv['display_sub_category'] = Species._sentence_case(_sv['sub_category'])
        _sv['display_major_category'] = Species._sentence_case(_sv['major_category'])
    has_new = any(s['status'] in ('new', 'similar') for s in species_validation)
    user_role = request.user.profile.role if hasattr(request.user, 'profile') else 'contributor'

    contributor_ids = pending.get('contributor_ids', [])
    contributor_names = []
    if contributor_ids:
        contributor_names = list(
            Contributor.objects.filter(id__in=contributor_ids).values_list('first_name', flat=True)
        )
        # Re-fetch with full names
        contributor_names = [
            c.get_full_name() for c in Contributor.objects.filter(id__in=contributor_ids)
        ]

    return render(request, 'contributor/preview_assessment.html', {
        'pending': pending,
        'transects': pending['transects'],
        'species_validation': species_validation,
        'has_new_species': has_new,
        'user_role': user_role,
        'municipalities': Municipality.objects.all(),
        'contributor_names': contributor_names,
    })


@login_required
@contributor_required
def confirm_assessment(request):
    """Step 4: Save everything."""
    if request.method != 'POST':
        return redirect('upload_assessment')

    pending = request.session.get('pending_assessment')
    if not pending:
        messages.error(request, 'Session expired. Please start again.')
        return redirect('upload_assessment')

    municipality_id = pending['municipality_id']
    barangay_id = pending['barangay_id']
    assessment_date = pending['assessment_date']
    methodology = pending['methodology']

    municipality = get_object_or_404(Municipality, id=municipality_id)
    barangay = get_object_or_404(Barangay, id=barangay_id, municipality=municipality)

    # Auto-approve if admin/curator checked the box
    auto_approve = request.POST.get('auto_approve') == 'on'
    user_role = request.user.profile.role if hasattr(request.user, 'profile') else 'contributor'
    if auto_approve and user_role in ('admin', 'curator'):
        assessment_status = 'approved'
    else:
        assessment_status = 'submitted'

    assessment = Assessment.objects.create(
        municipality=municipality,
        barangay=barangay,
        assessment_date=assessment_date,
        methodology=methodology,
        status=assessment_status,
        uploaded_by=request.user,
        reviewed_by=request.user if auto_approve and user_role in ('admin', 'curator') else None,
        approved_at=timezone.now() if auto_approve and user_role in ('admin', 'curator') else None,
        description=pending.get('description', ''),
    )

    # Notify curators/admins about new submitted assessment
    if assessment_status == 'submitted':
        from django.contrib.auth import get_user_model
        User = get_user_model()
        curators = User.objects.filter(profile__role__in=['curator', 'admin'])
        for curator in curators:
            if curator != assessment.uploaded_by:
                uploaded_by_profile = getattr(assessment.uploaded_by, 'profile', None)
                uploaded_by_name = uploaded_by_profile.get_full_name() if uploaded_by_profile else ''
                create_assessment_notification(
                    curator, assessment, 'info',
                    'New Assessment Submitted',
                    f'Contributor {uploaded_by_name or assessment.uploaded_by.email} has submitted a new assessment for {assessment.barangay.name}, {assessment.municipality.name}.'
                )

    # Add contributors
    contributor_ids = pending.get('contributor_ids', [])
    if contributor_ids:
        contributors = Contributor.objects.filter(id__in=contributor_ids)
        assessment.contributors.set(contributors)

    import shutil, os

    # Move thesis PDF
    thesis_tmp = pending.get('thesis_tmp')
    if thesis_tmp and os.path.exists(thesis_tmp):
        dest_dir = os.path.join(settings.MEDIA_ROOT, 'assessments', 'thesis', str(assessment.id))
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, 'thesis.pdf')
        shutil.move(thesis_tmp, dest)
        assessment.thesis_pdf = os.path.join('assessments', 'thesis', str(assessment.id), 'thesis.pdf')
        assessment.save()

    # Move images
    for idx, img_tmp in enumerate(pending.get('image_tmps', [])):
        if os.path.exists(img_tmp):
            dest_dir = os.path.join(settings.MEDIA_ROOT, 'assessments', 'images', str(assessment.id))
            os.makedirs(dest_dir, exist_ok=True)
            ext = os.path.splitext(img_tmp)[1]
            dest = os.path.join(dest_dir, f'image_{idx}{ext}')
            shutil.move(img_tmp, dest)
            AssessmentImage.objects.create(assessment=assessment, image=os.path.join('assessments', 'images', str(assessment.id), f'image_{idx}{ext}'))

    # Create transects
    for t_info in pending['transects']:
        t_num = t_info['transect_number']

        def to_decimal(val):
            if val is None or val == '':
                return None
            try:
                d = Decimal(str(val))
                return d.quantize(Decimal('0.00000001'), rounding='ROUND_HALF_UP')
            except Exception:
                return None

        transect = Transect.objects.create(
            assessment=assessment,
            transect_number=t_num,
            shallow_start_lat=to_decimal(t_info.get('shallow_start_lat')),
            shallow_start_lng=to_decimal(t_info.get('shallow_start_lng')),
            shallow_end_lat=to_decimal(t_info.get('shallow_end_lat')),
            shallow_end_lng=to_decimal(t_info.get('shallow_end_lng')),
            deep_start_lat=to_decimal(t_info.get('deep_start_lat')),
            deep_start_lng=to_decimal(t_info.get('deep_start_lng')),
            deep_end_lat=to_decimal(t_info.get('deep_end_lat')),
            deep_end_lng=to_decimal(t_info.get('deep_end_lng')),
            shallow_depth=to_decimal(t_info.get('shallow_depth')),
            deep_depth=to_decimal(t_info.get('deep_depth')),
        )

        # Move shallow excel
        shallow_src = os.path.join(pending['tmp_dir'], f't{t_num}_shallow.xlsx')
        if not os.path.exists(shallow_src):
            shallow_src = os.path.join(pending['tmp_dir'], f't{t_num}_shallow.xls')
        if os.path.exists(shallow_src):
            dest_dir = os.path.join(settings.MEDIA_ROOT, 'assessments', 'transect_excel', str(assessment.id))
            os.makedirs(dest_dir, exist_ok=True)
            ext = os.path.splitext(shallow_src)[1]
            dest = os.path.join(dest_dir, f't{t_num}_shallow{ext}')
            shutil.move(shallow_src, dest)
            transect.shallow_excel = os.path.join('assessments', 'transect_excel', str(assessment.id), f't{t_num}_shallow{ext}')

        # Move deep excel
        deep_src = os.path.join(pending['tmp_dir'], f't{t_num}_deep.xlsx')
        if not os.path.exists(deep_src):
            deep_src = os.path.join(pending['tmp_dir'], f't{t_num}_deep.xls')
        if os.path.exists(deep_src):
            dest_dir = os.path.join(settings.MEDIA_ROOT, 'assessments', 'transect_excel', str(assessment.id))
            os.makedirs(dest_dir, exist_ok=True)
            ext = os.path.splitext(deep_src)[1]
            dest = os.path.join(dest_dir, f't{t_num}_deep{ext}')
            shutil.move(deep_src, dest)
            transect.deep_excel = os.path.join('assessments', 'transect_excel', str(assessment.id), f't{t_num}_deep{ext}')

        transect.save()

    # Cleanup
    tmp_dir = pending.get('tmp_dir')
    if tmp_dir and os.path.exists(tmp_dir):
        shutil.rmtree(tmp_dir, ignore_errors=True)
    del request.session['pending_assessment']

    if assessment_status == 'approved':
        species_count = populate_species_from_excel(assessment)
        save_barangay_transect_coords(assessment)
        if pending.get('is_custom_methodology'):
            CustomMethodology.objects.get_or_create(name=pending['methodology'])
        messages.success(request, f'Assessment auto-approved with {len(pending["transects"])} transect(s). {species_count} sub category record(s) created.')
    else:
        messages.success(request, f'Assessment submitted for review with {len(pending["transects"])} transect(s). Sub categories will be recorded upon approval.')

    notify_assessment_refresh('submit')

    # Redirect to appropriate dashboard based on role
    if user_role == 'admin':
        return redirect('admin_dashboard')
    elif user_role == 'curator':
        return redirect('curator_dashboard')
    else:
        return redirect('contributor_dashboard')


@login_required
@require_GET
def get_transect_suggestions(request):
    """API: Get previous transect locations for a given barangay from BarangayTransect records."""
    barangay_id = request.GET.get('barangay_id')
    if not barangay_id:
        return JsonResponse({'suggestions': []})

    barangay_transects = BarangayTransect.objects.filter(
        barangay_id=barangay_id,
    ).order_by('-created_at')[:50]

    suggestions = []
    for btc in barangay_transects:
        suggestions.append({
            'id': btc.id,
            'date': btc.created_at.strftime('%b %d, %Y') if btc.created_at else 'Unknown',
            'shallow_start_lat': str(btc.shallow_start_lat) if btc.shallow_start_lat else None,
            'shallow_start_lng': str(btc.shallow_start_lng) if btc.shallow_start_lng else None,
            'shallow_end_lat': str(btc.shallow_end_lat) if btc.shallow_end_lat else None,
            'shallow_end_lng': str(btc.shallow_end_lng) if btc.shallow_end_lng else None,
            'deep_start_lat': str(btc.deep_start_lat) if btc.deep_start_lat else None,
            'deep_start_lng': str(btc.deep_start_lng) if btc.deep_start_lng else None,
            'deep_end_lat': str(btc.deep_end_lat) if btc.deep_end_lat else None,
            'deep_end_lng': str(btc.deep_end_lng) if btc.deep_end_lng else None,
        })

    return JsonResponse({'suggestions': suggestions})


@login_required
@require_GET
def check_reference_match(request):
    """API: Check if entered coordinates match any existing BarangayTransect reference."""
    barangay_id = request.GET.get('barangay_id')
    if not barangay_id:
        return JsonResponse({'match': None})

    def to_decimal(val):
        if not val:
            return None
        try:
            return Decimal(str(val)).quantize(Decimal('0.00000001'))
        except Exception:
            return None

    shallow_start_lat = to_decimal(request.GET.get('shallow_start_lat'))
    shallow_start_lng = to_decimal(request.GET.get('shallow_start_lng'))
    shallow_end_lat = to_decimal(request.GET.get('shallow_end_lat'))
    shallow_end_lng = to_decimal(request.GET.get('shallow_end_lng'))
    deep_start_lat = to_decimal(request.GET.get('deep_start_lat'))
    deep_start_lng = to_decimal(request.GET.get('deep_start_lng'))
    deep_end_lat = to_decimal(request.GET.get('deep_end_lat'))
    deep_end_lng = to_decimal(request.GET.get('deep_end_lng'))

    # Need at least 2 filled to attempt a match
    filled = sum(1 for v in [shallow_start_lat, shallow_start_lng, shallow_end_lat, shallow_end_lng,
                              deep_start_lat, deep_start_lng, deep_end_lat, deep_end_lng] if v is not None)
    if filled < 2:
        return JsonResponse({'match': None})

    match = BarangayTransect.objects.filter(
        barangay_id=barangay_id,
        shallow_start_lat=shallow_start_lat,
        shallow_start_lng=shallow_start_lng,
        shallow_end_lat=shallow_end_lat,
        shallow_end_lng=shallow_end_lng,
        deep_start_lat=deep_start_lat,
        deep_start_lng=deep_start_lng,
        deep_end_lat=deep_end_lat,
        deep_end_lng=deep_end_lng,
    ).first()

    if match:
        return JsonResponse({
            'match': True,
            'ref_id': match.id,
            'date': match.created_at.strftime('%b %d, %Y') if match.created_at else 'Unknown',
            'source': match.source,
            'shallow_start_lat': str(match.shallow_start_lat) if match.shallow_start_lat else None,
            'shallow_start_lng': str(match.shallow_start_lng) if match.shallow_start_lng else None,
            'shallow_end_lat': str(match.shallow_end_lat) if match.shallow_end_lat else None,
            'shallow_end_lng': str(match.shallow_end_lng) if match.shallow_end_lng else None,
            'deep_start_lat': str(match.deep_start_lat) if match.deep_start_lat else None,
            'deep_start_lng': str(match.deep_start_lng) if match.deep_start_lng else None,
            'deep_end_lat': str(match.deep_end_lat) if match.deep_end_lat else None,
            'deep_end_lng': str(match.deep_end_lng) if match.deep_end_lng else None,
        })

    return JsonResponse({'match': None})


@login_required
@require_GET
def get_municipalities(request):
    """API: Get municipalities filtered by province_id."""
    province_id = request.GET.get('province_id')
    if not province_id:
        return JsonResponse({'municipalities': list(Municipality.objects.order_by('name').values('id', 'name'))})
    municipalities = Municipality.objects.filter(province_id=province_id).order_by('name').values('id', 'name')
    return JsonResponse({'municipalities': list(municipalities)})


@login_required
@require_GET
def get_barangays(request):
    """API: Get barangays for a municipality."""
    municipality_id = request.GET.get('municipality_id')
    if not municipality_id:
        return JsonResponse({'barangays': []})
    qs = Barangay.objects.filter(municipality_id=municipality_id)
    if request.GET.get('with_boundary'):
        barangays = [
            {'id': b.id, 'name': b.name, 'boundary': b.boundary_simple}
            for b in qs.defer('boundary')
        ]
    else:
        barangays = list(qs.values('id', 'name'))
    return JsonResponse({'barangays': barangays})


@login_required
def search_contributors(request):
    """API: Search contributors by name (system users + external)."""
    q = request.GET.get('q', '').strip()
    if len(q) < 1:
        return JsonResponse({'results': []})

    seen_ids = set()
    results = []

    # 1. Search approved system users — auto-link a Contributor if needed
    # Exclude the current user (uploader is already credited via uploaded_by)
    system_users = User.objects.filter(
        profile__status='approved',
    ).exclude(
        id=request.user.id
    ).filter(
        Q(first_name__icontains=q) |
        Q(last_name__icontains=q) |
        Q(email__icontains=q)
    ).distinct()[:20]

    for u in system_users:
        # Find or create a Contributor linked to this user
        contrib, _ = Contributor.objects.get_or_create(
            user=u,
            defaults={
                'first_name': u.first_name or u.email.split('@')[0],
                'last_name': u.last_name or '',
            }
        )
        if contrib.id not in seen_ids:
            seen_ids.add(contrib.id)
            results.append({
                'id': contrib.id,
                'name': contrib.get_full_name(),
                'email': u.email,
                'is_user': True,
            })

    # 2. Search external contributors (no linked user)
    externals = Contributor.objects.filter(
        user__isnull=True,
    ).filter(
        Q(first_name__icontains=q) |
        Q(last_name__icontains=q)
    ).distinct()[:20]

    for c in externals:
        if c.id not in seen_ids:
            seen_ids.add(c.id)
            results.append({
                'id': c.id,
                'name': c.get_full_name(),
                'email': '',
                'is_user': False,
            })

    return JsonResponse({'results': results})


@login_required
@require_POST
def create_contributor(request):
    """API: Create a new external contributor (non-system user)."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    import json
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    first_name = data.get('first_name', '').strip()
    last_name = data.get('last_name', '').strip()
    middle_initial = data.get('middle_initial', '').strip()[:1].upper()
    suffix = data.get('suffix', '').strip()

    if not first_name or not last_name:
        return JsonResponse({'error': 'First and last name are required.'}, status=400)

    contributor = Contributor.objects.create(
        first_name=first_name,
        last_name=last_name,
        middle_initial=middle_initial,
        suffix=suffix,
        user=None,
    )

    return JsonResponse({
        'id': contributor.id,
        'name': contributor.get_full_name(),
        'is_user': False,
    })


@login_required
@login_required
@contributor_required
def my_assessments(request):
    """View list of contributor's own assessments."""
    assessments = Assessment.objects.filter(uploaded_by=request.user).order_by('-assessment_date')
    stats = {
        'total': assessments.count(),
        'submitted': assessments.filter(status='submitted').count(),
        'approved': assessments.filter(status='approved').count(),
        'rejected': assessments.filter(status='rejected').count(),
    }
    return render(request, 'contributor/my_assessments.html', {
        'assessments': assessments,
        'stats': stats,
    })


@login_required
@contributor_required
def contributor_assessment_detail(request, assessment_id):
    """Contributor: View their own assessment details."""
    assessment = get_object_or_404(
        Assessment.objects.select_related(
            'municipality', 'barangay', 'uploaded_by', 'reviewed_by'
        ).prefetch_related('transects__species_data__species', 'images'),
        id=assessment_id,
        uploaded_by=request.user,
    )
    transects = assessment.transects.prefetch_related('species_data__species').all()

    parsed_species = []
    has_species_records = TransectSpecies.objects.filter(transect__assessment=assessment).exists()
    if not has_species_records:
        for transect in transects:
            if transect.shallow_excel and os.path.exists(transect.shallow_excel.path):
                sp, _ = parse_cpc_excel(transect.shallow_excel.path)
                for s in sp:
                    s['depth'] = 'Shallow'
                    s['transect_id'] = transect.id
                    s['transect_number'] = transect.transect_number
                    s['display_sub_category'] = Species._sentence_case(s['sub_category'])
                    s['display_major_category'] = Species._sentence_case(s['major_category'])
                    parsed_species.append(s)
            if transect.deep_excel and os.path.exists(transect.deep_excel.path):
                sp, _ = parse_cpc_excel(transect.deep_excel.path)
                for s in sp:
                    s['depth'] = 'Deep'
                    s['transect_id'] = transect.id
                    s['transect_number'] = transect.transect_number
                    s['display_sub_category'] = Species._sentence_case(s['sub_category'])
                    s['display_major_category'] = Species._sentence_case(s['major_category'])
                    parsed_species.append(s)

    return render(request, 'contributor/assessment_detail.html', {
        'assessment': assessment,
        'transects': transects,
        'parsed_species': parsed_species,
        'has_species_records': has_species_records,
        **_assessment_boundary_context(assessment),
    })


@login_required
@contributor_required
def delete_assessment(request, assessment_id):
    """Delete an assessment. Admins can delete any rejected assessment; the
    uploader (contributor or curator) can delete their own rejected assessment.
    Submitted and approved assessments are protected from deletion."""
    if request.method != 'POST':
        return redirect('my_assessments')

    user_role = request.user.profile.role if hasattr(request.user, 'profile') else 'contributor'

    with transaction.atomic():
        if user_role == 'admin':
            assessment = get_object_or_404(
                Assessment.objects.select_for_update(), id=assessment_id
            )
        else:
            assessment = get_object_or_404(
                Assessment.objects.select_for_update(), id=assessment_id, uploaded_by=request.user
            )

        # Only rejected assessments can be deleted
        if assessment.status != 'rejected':
            messages.error(request, 'Only rejected assessments can be deleted.')
            if user_role == 'admin':
                return redirect('admin_assessments')
            return redirect('curator_assessments' if user_role == 'curator' else 'my_assessments')

        # Delete associated files
        if assessment.thesis_pdf:
            thesis_path = assessment.thesis_pdf.path if hasattr(assessment.thesis_pdf, 'path') else None
            if thesis_path and os.path.exists(thesis_path):
                os.remove(thesis_path)
        for img in assessment.images.all():
            img_path = img.image.path if hasattr(img.image, 'path') else None
            if img_path and os.path.exists(img_path):
                os.remove(img_path)
        for transect in assessment.transects.all():
            if transect.shallow_excel:
                path = transect.shallow_excel.path if hasattr(transect.shallow_excel, 'path') else None
                if path and os.path.exists(path):
                    os.remove(path)
            if transect.deep_excel:
                path = transect.deep_excel.path if hasattr(transect.deep_excel, 'path') else None
                if path and os.path.exists(path):
                    os.remove(path)

        assessment.delete()
        messages.success(request, f'Assessment has been deleted.')
        from .audit import log_security_event
        log_security_event('assessment_deleted', request=request, details={'assessment_id': assessment_id})
        notify_assessment_refresh('delete')
    if user_role == 'admin':
        return redirect('admin_assessments')
    if user_role == 'curator':
        return redirect('curator_assessments')
    return redirect('my_assessments')


@login_required
@contributor_required
def edit_assessment(request, assessment_id):
    """Edit a rejected assessment and resubmit it for review. Only the
    user who uploaded the assessment can edit it (owner-only, regardless of
    role — contributor, curator, or admin), and only while its status is
    'rejected' (so they can fix problems flagged by the reviewer)."""
    assessment = get_object_or_404(
        Assessment.objects.select_related('municipality__province', 'barangay'),
        id=assessment_id,
        uploaded_by=request.user,
    )

    # Only rejected assessments can be edited
    if assessment.status != 'rejected':
        messages.error(request, 'Only rejected assessments can be edited. Approved and pending review assessments are protected.')
        return redirect('contributor_assessment_detail', assessment_id)

    municipality = assessment.municipality
    municipality_id = municipality.id
    barangay_id = assessment.barangay.id

    provinces = Province.objects.all().order_by('name')
    municipalities = Municipality.objects.filter(province=municipality.province).order_by('name')
    barangays = Barangay.objects.filter(municipality=municipality).order_by('name')
    custom_methodologies = CustomMethodology.objects.all()
    known_methods = set(v for v, _ in Assessment.METHODOLOGY_CHOICES) | set(
        custom_methodologies.values_list('name', flat=True)
    )

    # ---- Collect current contributors for the tag widget ----
    contributor_ids = []
    contributor_names = []
    for c in assessment.contributors.all():
        contributor_ids.append(str(c.id))
        contributor_names.append(c.get_full_name() or str(c.id))

    transects = assessment.transects.prefetch_related('species_data', 'species_data__species').all()
    max_num = max((t.transect_number for t in transects), default=0)

    # Existing images with URLs (removal tracked client-side by id)
    existing_images = []
    for img in assessment.images.all():
        try:
            url = img.image.url
            name = os.path.basename(img.image.name)
        except Exception:
            url, name = None, None
        existing_images.append({'id': img.id, 'url': url, 'name': name})

    thesis_url = assessment.thesis_pdf.url if assessment.thesis_pdf else None

    # Display blocks derived from the DB (used on GET and as a base)
    db_blocks = []
    for t in transects:
        block = {
            'key': f't{t.id}', 'id': t.id, 'transect_number': t.transect_number,
            'remove': False, 'existing': True, 'transect': t,
            'shallow_start_lat': str(t.shallow_start_lat) if t.shallow_start_lat else '',
            'shallow_start_lng': str(t.shallow_start_lng) if t.shallow_start_lng else '',
            'shallow_end_lat': str(t.shallow_end_lat) if t.shallow_end_lat else '',
            'shallow_end_lng': str(t.shallow_end_lng) if t.shallow_end_lng else '',
            'deep_start_lat': str(t.deep_start_lat) if t.deep_start_lat else '',
            'deep_start_lng': str(t.deep_start_lng) if t.deep_start_lng else '',
            'deep_end_lat': str(t.deep_end_lat) if t.deep_end_lat else '',
            'deep_end_lng': str(t.deep_end_lng) if t.deep_end_lng else '',
            'shallow_depth': str(t.shallow_depth) if t.shallow_depth else '',
            'deep_depth': str(t.deep_depth) if t.deep_depth else '',
            'shallow_excel_name': os.path.basename(t.shallow_excel.name) if t.shallow_excel else '',
            'deep_excel_name': os.path.basename(t.deep_excel.name) if t.deep_excel else '',
        }
        db_blocks.append(block)

    errors = []
    if request.method == 'POST':
        municipality_id = request.POST.get('municipality', municipality_id)
        barangay_id = request.POST.get('barangay', barangay_id)
        assessment_date = request.POST.get('assessment_date', '').strip()
        methodology = request.POST.get('methodology', 'photo_quadrat')
        methodology_other = request.POST.get('methodology_other', '').strip()
        is_custom_methodology = False
        if methodology == 'other':
            if not methodology_other:
                errors.append('Please specify the methodology name.')
            methodology = methodology_other
            is_custom_methodology = True

        if not all([municipality_id, barangay_id, assessment_date]):
            errors.append('Please fill in all required fields (province, municipality, barangay, assessment date).')

        try:
            from datetime import datetime as _dt
            parsed_date = _dt.strptime(assessment_date, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            errors.append('Invalid assessment date.')
            parsed_date = None

        description = request.POST.get('description', '').strip()
        contributor_ids = [x.strip() for x in request.POST.get('contributors', '').split(',') if x.strip()]
        contributor_names = [x.strip() for x in request.POST.get('contributor_names', '').split(',') if x.strip()]

        meth_value = 'other' if request.POST.get('methodology') == 'other' else request.POST.get('methodology', 'photo_quadrat')
        meth_other = methodology_other
        if meth_value not in known_methods and not meth_other:
            meth_value, meth_other = 'other', meth_value
        sel_municipality_id = municipality_id
        sel_barangay_id = barangay_id
        try:
            sel_province_id = Municipality.objects.get(id=municipality_id).province_id
        except Exception:
            sel_province_id = municipality.province_id

        # ---------------- Thesis PDF ----------------
        thesis_pdf = request.FILES.get('thesis_pdf')
        remove_thesis = request.POST.get('remove_thesis') == '1'
        if thesis_pdf:
            if thesis_pdf.size > 20 * 1024 * 1024:
                errors.append('Thesis PDF must be under 20 MB.')
            if not thesis_pdf.name.lower().endswith('.pdf'):
                errors.append('Thesis file must be a PDF.')
            elif not errors_is_thesis_valid(thesis_pdf):
                errors.append('Uploaded thesis is not a valid PDF file.')

        # ---------------- Images ----------------
        new_images = request.FILES.getlist('images')
        removed_image_ids = [x.strip() for x in request.POST.get('removed_image_ids', '').split(',') if x.strip()]
        for img in new_images:
            if img.size > 10 * 1024 * 1024:
                errors.append(f'Image "{img.name}" must be under 10 MB.')
            if not img.content_type.startswith('image/'):
                errors.append(f'File "{img.name}" is not a valid image.')

        remaining_images = sum(1 for i in existing_images if str(i['id']) not in removed_image_ids) + len(new_images)
        if remaining_images == 0:
            errors.append('Please keep or upload at least one assessment photo.')

        # ---------------- Transects ----------------
        block_keys = [b for b in request.POST.getlist('transect_block') if b.strip()]
        blocks = []
        seen_ids = {t.id for t in transects}
        next_new = max_num + 1
        for key in block_keys:
            remove = request.POST.get(f'{key}_remove') == '1'
            # New transects added client-side are just removed from the DOM, so
            # only existing ids need server-side deletion handling.
            if key.startswith('t') and key[1:].isdigit():
                t_id = int(key[1:])
                if t_id not in seen_ids:
                    continue
                transect = next((t for t in transects if t.id == t_id), None)
                if transect is None:
                    continue
                block = {
                    'key': key, 'id': t_id, 'transect_number': transect.transect_number,
                    'remove': remove, 'existing': True, 'transect': transect,
                }
            else:
                block = {
                    'key': key, 'id': None, 'transect_number': next_new,
                    'remove': remove, 'existing': False, 'transect': None,
                }
                next_new += 1

            if block['existing'] and block['transect']:
                block['shallow_excel_name'] = os.path.basename(block['transect'].shallow_excel.name) if block['transect'].shallow_excel else ''
                block['deep_excel_name'] = os.path.basename(block['transect'].deep_excel.name) if block['transect'].deep_excel else ''
            else:
                block['shallow_excel_name'] = ''
                block['deep_excel_name'] = ''

            for depth in ('shallow', 'deep'):
                for part in ('start_lat', 'start_lng', 'end_lat', 'end_lng'):
                    block[f'{depth}_{part}'] = request.POST.get(f'{key}_{depth}_{part}')
                block[f'{depth}_depth'] = (request.POST.get(f'{key}_{depth}_depth') or '').strip()
            blocks.append(block)

        if not blocks:
            errors.append('At least one transect is required.')
        else:
            for block in blocks:
                if block['remove']:
                    continue
                # Coordinate validation (reuse add_transect rules)
                coord_fields = [
                    ('shallow_start_lat', -90, 90), ('shallow_start_lng', -180, 180),
                    ('shallow_end_lat', -90, 90), ('shallow_end_lng', -180, 180),
                    ('deep_start_lat', -90, 90), ('deep_start_lng', -180, 180),
                    ('deep_end_lat', -90, 90), ('deep_end_lng', -180, 180),
                ]
                for field, min_v, max_v in coord_fields:
                    val = (block.get(field) or '').strip()
                    if not val:
                        errors.append(f'Transect {block["transect_number"]}: {field.replace("_", " ").title()} is required.')
                    else:
                        try:
                            num = float(val)
                            if num < min_v or num > max_v:
                                errors.append(f'Transect {block["transect_number"]}: {field.replace("_", " ").title()} must be between {min_v} and {max_v}.')
                        except (TypeError, ValueError):
                            errors.append(f'Transect {block["transect_number"]}: {field.replace("_", " ").title()} must be a valid number.')
                for label, val in (('Shallow depth', block.get('shallow_depth')), ('Deep depth', block.get('deep_depth'))):
                    if val and val.strip() != '':
                        try:
                            num = float(val)
                            if num <= 0 or num > 500:
                                errors.append(f'Transect {block["transect_number"]}: {label} must be between 0 and 500 meters.')
                        except (TypeError, ValueError):
                            errors.append(f'Transect {block["transect_number"]}: {label} must be a valid number.')
                # Excel files (existing transects keep current file unless replaced;
                # new transects require both shallow and deep files)
                for depth in ('shallow', 'deep'):
                    f = request.FILES.get(f'{block["key"]}_{depth}_excel')
                    block[f'{depth}_excel_file'] = f
                    if f:
                        if f.size > 5 * 1024 * 1024:
                            errors.append(f'Excel file "{f.name}" must be under 5 MB.')
                        if not f.name.lower().endswith(('.xlsx', '.xls')):
                            errors.append(f'File "{f.name}" is not a valid Excel file.')
                        elif f.size <= 5 * 1024 * 1024:
                            content_errors = _excel_content_errors(f)
                            if content_errors:
                                errors.append(f'Transect {block["transect_number"]}: Invalid {depth} Excel file - {" | ".join(content_errors)}.')
                    elif not block['existing']:
                        errors.append(f'Transect {block["transect_number"]}: Both shallow and deep Excel files are required for a new transect.')

        if errors:
            return render(request, 'contributor/edit_assessment.html', {
                'assessment': assessment,
                'provinces': provinces,
                'municipalities': municipalities,
                'barangays': barangays,
                'methodology_choices': Assessment.METHODOLOGY_CHOICES,
                'custom_methodologies': custom_methodologies,
                'transects': transects,
                'existing_images': existing_images,
                'thesis_url': thesis_url,
                'contributor_ids': ','.join(contributor_ids),
                'contributor_names': ','.join(contributor_names),
                'form': request.POST,
                'blocks': blocks,
                'errors': errors,
                'meth_value': meth_value,
                'meth_other': meth_other,
                'sel_province_id': sel_province_id,
                'sel_municipality_id': sel_municipality_id,
                'sel_barangay_id': sel_barangay_id,
            })

        # ---------------- Step 1: stage changes + build preview ----------------
        # Nothing is saved yet. Uploaded files are stashed on disk (they cannot
        # survive a redirect inside request.FILES), the transect species are
        # parsed, and duplicate detection runs before the final resubmission.

        stash_dir = os.path.join(settings.MEDIA_ROOT, 'tmp_edit', str(assessment.id))
        shutil.rmtree(stash_dir, ignore_errors=True)
        os.makedirs(stash_dir, exist_ok=True)

        new_image_paths = []
        for idx, img in enumerate(new_images):
            ext = os.path.splitext(img.name)[1]
            dest = os.path.join(stash_dir, f'img_{idx}{ext}')
            with open(dest, 'wb') as fh:
                for chunk in img.chunks():
                    fh.write(chunk)
            new_image_paths.append(dest)

        thesis_path = None
        if thesis_pdf and errors_is_thesis_valid(thesis_pdf):
            ext = os.path.splitext(thesis_pdf.name)[1]
            thesis_path = os.path.join(stash_dir, f'thesis{ext}')
            with open(thesis_path, 'wb') as fh:
                for chunk in thesis_pdf.chunks():
                    fh.write(chunk)

        for block in blocks:
            for depth in ('shallow', 'deep'):
                f = block.get(f'{depth}_excel_file')
                if f:
                    ext = os.path.splitext(f.name)[1]
                    p = os.path.join(stash_dir, f'{block["key"]}_{depth}{ext}')
                    with open(p, 'wb') as fh:
                        for chunk in f.chunks():
                            fh.write(chunk)
                    block[f'{depth}_stash_path'] = p
                else:
                    block[f'{depth}_stash_path'] = None

        stash_blocks = []
        for block in blocks:
            stash_blocks.append({
                'key': block['key'],
                'id': block['id'],
                'transect_number': block['transect_number'],
                'remove': bool(block['remove']),
                'existing': bool(block['existing']),
                'shallow_excel_name': block.get('shallow_excel_name', ''),
                'deep_excel_name': block.get('deep_excel_name', ''),
                'shallow_start_lat': block.get('shallow_start_lat'),
                'shallow_start_lng': block.get('shallow_start_lng'),
                'shallow_end_lat': block.get('shallow_end_lat'),
                'shallow_end_lng': block.get('shallow_end_lng'),
                'deep_start_lat': block.get('deep_start_lat'),
                'deep_start_lng': block.get('deep_start_lng'),
                'deep_end_lat': block.get('deep_end_lat'),
                'deep_end_lng': block.get('deep_end_lng'),
                'shallow_depth': block.get('shallow_depth'),
                'deep_depth': block.get('deep_depth'),
                'shallow_stash_path': block.get('shallow_stash_path'),
                'deep_stash_path': block.get('deep_stash_path'),
            })

        stash = {
            'assessment_id': assessment.id,
            'municipality_id': municipality_id,
            'barangay_id': barangay_id,
            'parsed_date': parsed_date.isoformat() if parsed_date else None,
            'methodology': methodology,
            'is_custom_methodology': is_custom_methodology,
            'description': description,
            'contributor_ids': contributor_ids,
            'contributor_names': contributor_names,
            'removed_image_ids': removed_image_ids,
            'remove_thesis': remove_thesis,
            'thesis_path': thesis_path,
            'new_image_paths': new_image_paths,
            'stash_dir': stash_dir,
            'blocks': stash_blocks,
        }

        preview_blocks, dup_warnings, species_count = _build_edit_preview(assessment, stash)
        request.session['edit_stash'] = stash

        from . import context_processors as _cp
        return render(request, 'contributor/edit_confirm.html', {
            'assessment': assessment,
            'blocks': preview_blocks,
            'dup_warnings': dup_warnings,
            'species_count': species_count,
            'municipality': Municipality.objects.get(id=municipality_id),
            'barangay': Barangay.objects.get(id=barangay_id),
            'methodology': methodology,
            'methodology_choices': Assessment.METHODOLOGY_CHOICES,
            'methodology_display': dict(Assessment.METHODOLOGY_CHOICES).get(methodology, methodology),
            'assessment_date': parsed_date or assessment.assessment_date,
            'base_template': _cp.role_base_template(request)['base_template'],
            'role_label': _cp.role_base_template(request)['role_label'],
        })

        

    return render(request, 'contributor/edit_assessment.html', {
        'assessment': assessment,
        'provinces': provinces,
        'municipalities': municipalities,
        'barangays': barangays,
        'methodology_choices': Assessment.METHODOLOGY_CHOICES,
        'custom_methodologies': custom_methodologies,
        'transects': transects,
        'existing_images': existing_images,
        'thesis_url': thesis_url,
        'contributor_ids': ','.join(contributor_ids),
        'contributor_names': ','.join(contributor_names),
        'blocks': db_blocks,
        'meth_value': 'other' if not known_methods or assessment.methodology not in known_methods else assessment.methodology,
        'meth_other': '' if assessment.methodology in known_methods else assessment.methodology,
        'sel_province_id': municipality.province_id,
        'sel_municipality_id': municipality_id,
        'sel_barangay_id': barangay_id,
        'barangay_boundary': _location_boundary_json(assessment.barangay),
    })


def _build_edit_preview(assessment, stash):
    """Parse species for every transect in a stashed edit and run duplicate
    detection. Returns (preview_blocks, dup_warnings, species_count)."""
    def _parse_path(path):
        try:
            species, _ = parse_cpc_excel(path)
            for _sp in species:
                _sp['display_sub_category'] = Species._sentence_case(_sp['sub_category'])
                _sp['display_major_category'] = Species._sentence_case(_sp['major_category'])
            return species
        except Exception:
            return []

    preview_blocks = []
    for sb in stash['blocks']:
        pb = dict(sb)
        if pb['remove']:
            pb['shallow_species'] = []
            pb['deep_species'] = []
        else:
            for depth in ('shallow', 'deep'):
                path = pb.get(f'{depth}_stash_path')
                if not path and pb.get('id'):
                    t_obj = Transect.objects.filter(id=pb['id']).first()
                    if t_obj:
                        fld = t_obj.shallow_excel if depth == 'shallow' else t_obj.deep_excel
                        path = fld.path if (fld and hasattr(fld, 'path')) else None
                if path and os.path.exists(path):
                    species = _parse_path(path)
                else:
                    species = []
                pb[f'{depth}_species'] = species
                pb[f'{depth}_count'] = len(species)
        preview_blocks.append(pb)

    dup_warnings = []
    for pb in preview_blocks:
        if pb['remove']:
            continue
        others = [o for o in preview_blocks if o is not pb and not o['remove']]
        for depth in ('shallow', 'deep'):
            if pb.get(f'{depth}_species'):
                dup_warnings.extend(check_duplicate_species(
                    pb[f'{depth}_species'], depth, others,
                    barangay_id=stash.get('barangay_id'),
                    assessment_id=assessment.id))
    dup_warnings = list(dict.fromkeys(dup_warnings))

    species_count = sum(
        pb.get('shallow_count', 0) + pb.get('deep_count', 0)
        for pb in preview_blocks
    )
    return preview_blocks, dup_warnings, species_count


def _finalize_edit_save(request, assessment, stash):
    """Apply a stashed edit: persist staged files into MEDIA, clear review
    fields, re-queue the assessment and notify curators/admins."""
    from datetime import datetime as _dt
    municipality = Municipality.objects.get(id=stash['municipality_id'])
    barangay = Barangay.objects.get(id=stash['barangay_id'], municipality=municipality)
    assessment.municipality = municipality
    assessment.barangay = barangay
    if stash.get('parsed_date'):
        assessment.assessment_date = _dt.strptime(stash['parsed_date'], '%Y-%m-%d').date()
    assessment.methodology = stash['methodology']
    assessment.description = stash.get('description', '')
    assessment.status = 'submitted'
    assessment.reviewed_by = None
    assessment.approved_at = None
    assessment.notes = ''
    assessment.condition = None
    assessment.overall_coral_cover = None
    assessment.save()

    contributor_ids = stash.get('contributor_ids') or []
    contributors = Contributor.objects.filter(id__in=contributor_ids) if contributor_ids else Contributor.objects.none()
    assessment.contributors.set(contributors)

    # Thesis PDF: replace or remove
    thesis_path = stash.get('thesis_path')
    if thesis_path and os.path.exists(thesis_path):
        if assessment.thesis_pdf:
            old_path = assessment.thesis_pdf.path if hasattr(assessment.thesis_pdf, 'path') else None
            if old_path and os.path.exists(old_path):
                os.remove(old_path)
        dest_dir = os.path.join(settings.MEDIA_ROOT, 'assessments', 'thesis', str(assessment.id))
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, 'thesis.pdf')
        shutil.copyfile(thesis_path, dest)
        assessment.thesis_pdf = os.path.join('assessments', 'thesis', str(assessment.id), 'thesis.pdf')
        assessment.save()
    elif stash.get('remove_thesis') in (True, '1', 'true') and assessment.thesis_pdf:
        old_path = assessment.thesis_pdf.path if hasattr(assessment.thesis_pdf, 'path') else None
        if old_path and os.path.exists(old_path):
            os.remove(old_path)
        assessment.thesis_pdf = None
        assessment.save()

    # Images: remove marked, add new
    for img in assessment.images.all():
        if str(img.id) in (stash.get('removed_image_ids') or []):
            img_path = img.image.path if hasattr(img.image, 'path') else None
            if img_path and os.path.exists(img_path):
                os.remove(img_path)
            img.delete()
    for idx, img_path in enumerate(stash.get('new_image_paths') or []):
        if not os.path.exists(img_path):
            continue
        dest_dir = os.path.join(settings.MEDIA_ROOT, 'assessments', 'images', str(assessment.id))
        os.makedirs(dest_dir, exist_ok=True)
        ext = os.path.splitext(img_path)[1]
        dest = os.path.join(dest_dir, f'image_{idx}{ext}')
        shutil.copyfile(img_path, dest)
        AssessmentImage.objects.create(
            assessment=assessment,
            image=os.path.join('assessments', 'images', str(assessment.id), f'image_{idx}{ext}'),
        )

    # Transects: delete removed, update kept, create new
    def _to_decimal(val):
        if val is None or val == '':
            return None
        try:
            d = Decimal(str(val))
            return d.quantize(Decimal('0.00000001'), rounding='ROUND_HALF_UP')
        except Exception:
            return None

    assessment_id_str = str(assessment.id)
    for block in stash['blocks']:
        if block['remove']:
            t = Transect.objects.filter(id=block['id']).first() if block.get('id') else None
            if t:
                for fld in (t.shallow_excel, t.deep_excel):
                    if fld:
                        p = fld.path if hasattr(fld, 'path') else None
                        if p and os.path.exists(p):
                            os.remove(p)
                t.delete()
            continue
        if block.get('id'):
            t = Transect.objects.filter(id=block['id']).first()
            if not t:
                continue
            t.shallow_start_lat = _to_decimal(block.get('shallow_start_lat'))
            t.shallow_start_lng = _to_decimal(block.get('shallow_start_lng'))
            t.shallow_end_lat = _to_decimal(block.get('shallow_end_lat'))
            t.shallow_end_lng = _to_decimal(block.get('shallow_end_lng'))
            t.deep_start_lat = _to_decimal(block.get('deep_start_lat'))
            t.deep_start_lng = _to_decimal(block.get('deep_start_lng'))
            t.deep_end_lat = _to_decimal(block.get('deep_end_lat'))
            t.deep_end_lng = _to_decimal(block.get('deep_end_lng'))
            t.shallow_depth = _to_decimal(block.get('shallow_depth'))
            t.deep_depth = _to_decimal(block.get('deep_depth'))
            t.save()
        else:
            t = Transect.objects.create(
                assessment=assessment,
                transect_number=block['transect_number'],
                shallow_start_lat=_to_decimal(block.get('shallow_start_lat')),
                shallow_start_lng=_to_decimal(block.get('shallow_start_lng')),
                shallow_end_lat=_to_decimal(block.get('shallow_end_lat')),
                shallow_end_lng=_to_decimal(block.get('shallow_end_lng')),
                deep_start_lat=_to_decimal(block.get('deep_start_lat')),
                deep_start_lng=_to_decimal(block.get('deep_start_lng')),
                deep_end_lat=_to_decimal(block.get('deep_end_lat')),
                deep_end_lng=_to_decimal(block.get('deep_end_lng')),
                shallow_depth=_to_decimal(block.get('shallow_depth')),
                deep_depth=_to_decimal(block.get('deep_depth')),
            )
        for depth in ('shallow', 'deep'):
            src = block.get(f'{depth}_stash_path')
            if src and os.path.exists(src):
                dest_dir = os.path.join(settings.MEDIA_ROOT, 'assessments', 'transect_excel', assessment_id_str)
                os.makedirs(dest_dir, exist_ok=True)
                ext = os.path.splitext(src)[1]
                dest = os.path.join(dest_dir, f't{block["transect_number"]}_{depth}{ext}')
                shutil.copyfile(src, dest)
                rel = os.path.join('assessments', 'transect_excel', assessment_id_str, f't{block["transect_number"]}_{depth}{ext}')
                if depth == 'shallow':
                    t.shallow_excel = rel
                else:
                    t.deep_excel = rel
                t.save()

    # Clear stale species; they are re-parsed at approval time
    TransectSpecies.objects.filter(transect__assessment=assessment).delete()

    if stash.get('is_custom_methodology'):
        CustomMethodology.objects.get_or_create(name=stash['methodology'])

    curators = User.objects.filter(profile__role__in=['curator', 'admin'])
    for curator in curators:
        if curator != assessment.uploaded_by:
            uploaded_by_profile = getattr(assessment.uploaded_by, 'profile', None)
            uploaded_by_name = uploaded_by_profile.get_full_name() if uploaded_by_profile else ''
            create_assessment_notification(
                curator, assessment, 'info',
                'Assessment Resubmitted',
                f'Contributor {uploaded_by_name or assessment.uploaded_by.email} has resubmitted the assessment for {assessment.barangay.name}, {assessment.municipality.name} after being rejected.'
            )
    from .audit import log_security_event
    log_security_event('assessment_edited', request=request, details={'assessment_id': assessment.id})
    notify_assessment_refresh('submit')


@login_required
def edit_confirm(request, assessment_id):
    assessment = get_object_or_404(Assessment, id=assessment_id, uploaded_by=request.user)
    stash = request.session.get('edit_stash')
    if not stash or int(stash.get('assessment_id', 0)) != assessment.id:
        messages.error(request, 'Your edit preview has expired. Please review your changes again.')
        return redirect('edit_assessment', assessment_id=assessment.id)
    if assessment.status != 'rejected':
        shutil.rmtree(stash.get('stash_dir', ''), ignore_errors=True)
        request.session.pop('edit_stash', None)
        messages.error(request, 'This assessment can no longer be edited.')
        return redirect('my_assessments')

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'confirm':
            _finalize_edit_save(request, assessment, stash)
            shutil.rmtree(stash.get('stash_dir', ''), ignore_errors=True)
            request.session.pop('edit_stash', None)
            messages.success(request, 'Assessment has been updated and resubmitted for review.')
            return redirect('my_assessments')
        shutil.rmtree(stash.get('stash_dir', ''), ignore_errors=True)
        request.session.pop('edit_stash', None)
        messages.info(request, 'Changes discarded. Nothing was saved.')
        return redirect('edit_assessment', assessment_id=assessment.id)

    preview_blocks, dup_warnings, species_count = _build_edit_preview(assessment, stash)
    from . import context_processors as _cp
    from datetime import datetime as _dt
    try:
        preview_date = _dt.strptime(stash.get('parsed_date'), '%Y-%m-%d').date() if stash.get('parsed_date') else assessment.assessment_date
    except Exception:
        preview_date = assessment.assessment_date
    return render(request, 'contributor/edit_confirm.html', {
        'assessment': assessment,
        'blocks': preview_blocks,
        'dup_warnings': dup_warnings,
        'species_count': species_count,
        'municipality': Municipality.objects.get(id=stash['municipality_id']),
        'barangay': Barangay.objects.get(id=stash['barangay_id']),
        'methodology': stash['methodology'],
        'methodology_choices': Assessment.METHODOLOGY_CHOICES,
        'methodology_display': dict(Assessment.METHODOLOGY_CHOICES).get(stash['methodology'], stash['methodology']),
        'assessment_date': preview_date,
        'base_template': _cp.role_base_template(request)['base_template'],
        'role_label': _cp.role_base_template(request)['role_label'],
    })


def errors_is_thesis_valid(thesis_pdf):
    """Validate a thesis PDF file; returns True if valid."""
    try:
        thesis_pdf.seek(0)
        header = thesis_pdf.read(5)
        thesis_pdf.seek(0)
        return header.startswith(b'%PDF')
    except Exception:
        thesis_pdf.seek(0)
        return True


def _excel_content_errors(f):
    """Parse an uploaded CPCe Excel file and return human-readable content errors.

    Mirrors the upload flow so edited/uploaded JD Excel files get the same
    format warnings (Sub Category, Major Category, Cover) before saving."""
    ext = os.path.splitext(f.name)[1]
    fd, tmp_path = tempfile.mkstemp(suffix=ext)
    try:
        with os.fdopen(fd, 'wb') as tmp:
            for chunk in f.chunks():
                tmp.write(chunk)
        # File is fully closed here so openpyxl/pandas can reopen it safely on
        # Windows (reopening an open NamedTemporaryFile raises Errno 13).
        try:
            species, parse_errors = parse_cpc_excel(tmp_path)
        except Exception as e:
            parse_errors = [str(e)]
            species = []
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
    if species:
        return []
    if parse_errors:
        return parse_errors
    return ['No valid sub category data (Sub Category, Major Category, Cover)']


# ==================== ADMIN ASSESSMENT REVIEW VIEWS ====================

def _admin_assessments_filter_context(request):
    """Return the paginated/filtered assessments context shared by the full page
    and the AJAX results partial. Keeps server-side filtering in one place."""
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger

    assessments = Assessment.objects.select_related(
        'municipality', 'barangay', 'uploaded_by', 'reviewed_by'
    ).prefetch_related('transects').all()

    status_filter = request.GET.get('status', '')
    search_query = request.GET.get('search', '')
    municipality_filter = request.GET.get('municipality', '')
    province_filter = request.GET.get('province', '')
    date_from = request.GET.get('date_from', '')
    date_to = request.GET.get('date_to', '')
    sort_by = request.GET.get('sort', '-assessment_date')

    if not province_filter:
        municipality_filter = ''
    elif municipality_filter and not Municipality.objects.filter(id=municipality_filter, province__id=province_filter).exists():
        municipality_filter = ''

    ALLOWED_SORTS = {
        'assessment_date': 'assessment_date',
        '-assessment_date': '-assessment_date',
        'id': 'id',
        '-id': '-id',
        'barangay': 'barangay__name',
        '-barangay': '-barangay__name',
        'municipality': 'municipality__name',
        '-municipality': '-municipality__name',
        'uploaded_by': 'uploaded_by__email',
        '-uploaded_by': '-uploaded_by__email',
        'status': 'status',
        '-status': '-status',
        'coral_cover': 'overall_coral_cover',
        '-coral_cover': '-overall_coral_cover',
        'transects': 'transect_count',
    }
    if sort_by in ALLOWED_SORTS:
        if sort_by == 'transects':
            assessments = assessments.annotate(transect_count=Count('transects')).order_by('-transect_count')
        else:
            assessments = assessments.order_by(ALLOWED_SORTS[sort_by])
    else:
        assessments = assessments.order_by('-assessment_date')

    if status_filter:
        assessments = assessments.filter(status=status_filter)
    if municipality_filter and province_filter:
        assessments = assessments.filter(municipality__id=municipality_filter)
    if province_filter:
        assessments = assessments.filter(municipality__province__id=province_filter)
    if date_from:
        try:
            assessments = assessments.filter(assessment_date__gte=date_from)
        except (ValueError, TypeError):
            pass
    if date_to:
        try:
            assessments = assessments.filter(assessment_date__lte=date_to)
        except (ValueError, TypeError):
            pass
    if search_query:
        assessments = assessments.filter(
            Q(barangay__name__icontains=search_query) |
            Q(municipality__name__icontains=search_query) |
            Q(municipality__province__name__icontains=search_query) |
            Q(uploaded_by__email__icontains=search_query) |
            Q(uploaded_by__first_name__icontains=search_query) |
            Q(uploaded_by__last_name__icontains=search_query) |
            Q(description__icontains=search_query) |
            Q(notes__icontains=search_query) |
            Q(contributors__first_name__icontains=search_query) |
            Q(contributors__last_name__icontains=search_query)
        ).distinct()

    total_count = assessments.count()

    # Paginate with a user-selectable page size.
    per_page_options = [10, 25, 50, 100]
    try:
        per_page = int(request.GET.get('per_page', per_page_options[0]))
    except (ValueError, TypeError):
        per_page = per_page_options[0]
    if per_page not in per_page_options:
        per_page = per_page_options[0]

    paginator = Paginator(assessments, per_page)
    page = request.GET.get('page', 1)
    try:
        assessments_page = paginator.page(page)
    except PageNotAnInteger:
        assessments_page = paginator.page(1)
    except EmptyPage:
        assessments_page = paginator.page(paginator.num_pages)

    stats = {
        'total': Assessment.objects.count(),
        'submitted': Assessment.objects.filter(status='submitted').count(),
        'approved': Assessment.objects.filter(status='approved').count(),
        'rejected': Assessment.objects.filter(status='rejected').count(),
    }

    return {
        'assessments': assessments_page,
        'page_obj': assessments_page,
        'status_filter': status_filter,
        'search_query': search_query,
        'municipality_filter': municipality_filter,
        'province_filter': province_filter,
        'date_from': date_from,
        'date_to': date_to,
        'sort_by': sort_by,
        'total_count': total_count,
        'per_page': per_page,
        'per_page_str': str(per_page),
        'per_page_options': per_page_options,
        'stats': stats,
    }


@login_required
@admin_required
def admin_assessments(request):
    """Admin: List all assessments with filters, sorting, and search."""
    context = _admin_assessments_filter_context(request)

    # Only id/name are used in the template - defer the heavy GeoJSON columns
    # and prefetch municipalities to avoid an N+1 (one query per province).
    municipalities = Municipality.objects.defer('boundary', 'boundary_simple').order_by('name')
    provinces = (
        Province.objects.defer('boundary', 'boundary_simple')
        .prefetch_related(Prefetch(
            'municipalities',
            queryset=Municipality.objects.only('id', 'name', 'province_id').order_by('name'),
        ))
        .order_by('name')
    )
    if context['province_filter']:
        municipalities = municipalities.filter(province__id=context['province_filter'])

    context.update({
        'municipalities': municipalities,
        'provinces': provinces,
        'selected_province': Province.objects.defer('boundary', 'boundary_simple').filter(id=context['province_filter']).first() if context['province_filter'] else None,
        'selected_municipality': Municipality.objects.defer('boundary', 'boundary_simple').filter(id=context['municipality_filter']).first() if context['municipality_filter'] else None,
    })
    return render(request, 'admin/assessments/index.html', context)


@login_required
@admin_required
def admin_assessments_ajax(request):
    """AJAX: Render only the filtered results (chips, info bar, table, pagination)."""
    context = _admin_assessments_filter_context(request)
    return render(request, 'admin/assessments/_results.html', context)


@login_required
@admin_required
def admin_bulk_delete_assessments(request):
    """Admin: Bulk delete selected assessments. Only rejected can be deleted."""
    if request.method == 'POST':
        ids = request.POST.getlist('ids')
        if not ids:
            messages.warning(request, 'No assessments selected.')
            return redirect('admin_assessments')
        deleted = []
        skipped = []
        for aid in ids:
            try:
                a = Assessment.objects.get(id=aid)
            except Assessment.DoesNotExist:
                continue
            if a.status in ('submitted', 'approved'):
                skipped.append(a.get_status_display())
            else:
                deleted.append(a.get_status_display())
                a.delete()
        if deleted:
            messages.success(request, f'Deleted {len(deleted)} assessment(s) ({", ".join(deleted)}).')
            notify_assessment_refresh('bulk_delete')
        if skipped:
            messages.warning(request, f'Skipped {len(skipped)} assessment(s) pending or approved ({", ".join(skipped)}).')
    return redirect('admin_assessments')


@login_required
@admin_required
def admin_assessment_detail(request, assessment_id):
    """Admin: View assessment details with duplicate detection."""
    assessment = get_object_or_404(
        Assessment.objects.select_related(
            'municipality', 'barangay', 'uploaded_by', 'reviewed_by'
        ).prefetch_related('transects__species_data__species', 'images'),
        id=assessment_id,
    )
    transects = assessment.transects.prefetch_related(
        Prefetch('species_data', queryset=TransectSpecies.objects.select_related('species').order_by(
            Case(When(depth='shallow', then=0), When(depth='deep', then=1)),
            'species__major_category', 'species__sub_category'
        ))
    ).all()

    # Parse Excel files on-the-fly if no species records yet
    parsed_species = []
    has_species_records = TransectSpecies.objects.filter(transect__assessment=assessment).exists()
    if not has_species_records:
        for transect in transects:
            if transect.shallow_excel and os.path.exists(transect.shallow_excel.path):
                sp, _ = parse_cpc_excel(transect.shallow_excel.path)
                for s in sp:
                    s['depth'] = 'Shallow'
                    s['transect_id'] = transect.id
                    s['transect_number'] = transect.transect_number
                    s['display_sub_category'] = Species._sentence_case(s['sub_category'])
                    s['display_major_category'] = Species._sentence_case(s['major_category'])
                    parsed_species.append(s)
            if transect.deep_excel and os.path.exists(transect.deep_excel.path):
                sp, _ = parse_cpc_excel(transect.deep_excel.path)
                for s in sp:
                    s['depth'] = 'Deep'
                    s['transect_id'] = transect.id
                    s['transect_number'] = transect.transect_number
                    s['display_sub_category'] = Species._sentence_case(s['sub_category'])
                    s['display_major_category'] = Species._sentence_case(s['major_category'])
                    parsed_species.append(s)

    return render(request, 'admin/assessments/detail.html', {
        'assessment': assessment,
        'transects': transects,
        'parsed_species': parsed_species,
        'has_species_records': has_species_records,
        **_assessment_boundary_context(assessment),
    })


@login_required
@admin_required
def admin_confirm_approval(request, assessment_id):
    """Admin: Show approval warnings before confirming."""
    try:
        assessment = Assessment.objects.select_related(
            'municipality', 'barangay', 'uploaded_by'
        ).get(id=assessment_id)
    except Assessment.DoesNotExist:
        messages.error(request, f'Assessment does not exist anymore. It may have been deleted by another user.')
        return redirect('admin_assessments')

    if assessment.status != 'submitted':
        status_display = assessment.get_status_display()
        messages.warning(request, f'Assessment is no longer pending review. It was already {status_display} by another user.')
        return redirect('admin_assessments')

    transects = assessment.transects.all()

    # Parse Excel files to get species data
    all_species = []
    for transect in transects:
        if transect.shallow_excel and os.path.exists(transect.shallow_excel.path):
            species_list, _ = parse_cpc_excel(transect.shallow_excel.path)
            for sp in species_list:
                sp['transect'] = transect.transect_number
                sp['depth'] = 'Shallow'
                sp['display_sub_category'] = Species._sentence_case(sp['sub_category'])
                sp['display_major_category'] = Species._sentence_case(sp['major_category'])
                all_species.append(sp)
        if transect.deep_excel and os.path.exists(transect.deep_excel.path):
            species_list, _ = parse_cpc_excel(transect.deep_excel.path)
            for sp in species_list:
                sp['transect'] = transect.transect_number
                sp['depth'] = 'Deep'
                sp['display_sub_category'] = Species._sentence_case(sp['sub_category'])
                sp['display_major_category'] = Species._sentence_case(sp['major_category'])
                all_species.append(sp)

    duplicate_warnings, within_warnings, unique_new = get_review_warnings(all_species, assessment)

    has_warnings = bool(duplicate_warnings or within_warnings or unique_new)

    return render(request, 'admin/assessments/confirm_approval.html', {
        'assessment': assessment,
        'transects': transects,
        'all_species': all_species,
        'duplicate_warnings': duplicate_warnings,
        'within_warnings': within_warnings,
        'new_species': unique_new,
        'has_warnings': has_warnings,
        **_assessment_boundary_context(assessment),
    })


@login_required
@admin_required
def admin_assessment_action(request, assessment_id):
    """Admin: Approve, reject, or return assessment to pending."""
    from .audit import log_security_event
    with transaction.atomic():
        try:
            assessment = Assessment.objects.select_for_update().get(id=assessment_id)
        except Assessment.DoesNotExist:
            messages.error(request, f'Assessment does not exist anymore. It may have been deleted by another user.')
            return redirect('admin_assessments')

        action = request.POST.get('action')
        built_in = {val for val, label in Assessment.METHODOLOGY_CHOICES}

        if action in ('approve', 'reject') and assessment.status != 'submitted':
            status_display = assessment.get_status_display()
            messages.warning(request, f'Assessment is no longer pending review. It was already {status_display} by another user. Please refresh the page.')
            return redirect('admin_assessments')

        if action == 'return_to_pending' and assessment.status not in ('approved', 'rejected'):
            status_display = assessment.get_status_display()
            messages.warning(request, f'Assessment cannot be returned to pending. Current status: {status_display}. Please refresh the page.')
            return redirect('admin_assessments')

        if action == 'approve':
            assessment.status = 'approved'
            assessment.reviewed_by = request.user
            assessment.approved_at = timezone.now()
            assessment.save()
            species_count = populate_species_from_excel(assessment)
            save_barangay_transect_coords(assessment)
            if assessment.methodology not in built_in:
                CustomMethodology.objects.get_or_create(name=assessment.methodology)
            messages.success(request, f'Assessment approved. {species_count} sub category record(s) created.')
            log_security_event('assessment_approved', request=request, details={'assessment_id': assessment.id})
            if assessment.uploaded_by != request.user:
                create_assessment_notification(
                    assessment.uploaded_by, assessment, 'approved',
                    f'Assessment Approved',
                    f'Your assessment for {assessment.barangay.name}, {assessment.municipality.name} has been approved by {request.user.profile.get_full_name() or request.user.email}.'
                )
        elif action == 'reject':
            rejection_reason = request.POST.get('rejection_reason', '')
            assessment.status = 'rejected'
            assessment.reviewed_by = request.user
            assessment.approved_at = None
            assessment.notes = rejection_reason
            assessment.save()
            messages.info(request, f'Assessment has been rejected.')
            log_security_event('assessment_rejected', request=request, details={'assessment_id': assessment.id, 'reason': rejection_reason})
            if assessment.uploaded_by != request.user:
                create_assessment_notification(
                    assessment.uploaded_by, assessment, 'rejected',
                    f'Assessment Rejected',
                    f'Your assessment for {assessment.barangay.name}, {assessment.municipality.name} has been rejected. Reason: {rejection_reason or "No reason provided."}'
                )
        elif action == 'return_to_pending':
            assessment.status = 'submitted'
            assessment.reviewed_by = None
            assessment.approved_at = None
            assessment.notes = ''
            assessment.overall_coral_cover = None
            assessment.condition = None
            assessment.save()
            log_security_event('assessment_rejected', request=request, details={'assessment_id': assessment.id, 'reason': 'returned_to_pending'})
            if assessment.uploaded_by != request.user:
                create_assessment_notification(
                    assessment.uploaded_by, assessment, 'returned',
                    f'Assessment Returned to Pending',
                    f'Your assessment for {assessment.barangay.name}, {assessment.municipality.name} has been returned to pending review.'
                )
            if assessment.methodology not in built_in:
                other_approved = Assessment.objects.filter(
                    status='approved', methodology=assessment.methodology
                ).exclude(id=assessment.id).exists()
                if not other_approved:
                    CustomMethodology.objects.filter(name=assessment.methodology).delete()
            cleanup_barangay_transect_coords(assessment)
            transects = assessment.transects.all()
            species_ids = list(TransectSpecies.objects.filter(
                transect__in=transects
            ).values_list('species_id', flat=True).distinct())
            deleted, _ = TransectSpecies.objects.filter(transect__in=transects).delete()
            if species_ids:
                other_approved_species = set(TransectSpecies.objects.filter(
                    transect__assessment__status='approved'
                ).exclude(transect__assessment=assessment).values_list('species_id', flat=True).distinct())
                orphan_ids = set(species_ids) - other_approved_species
                if orphan_ids:
                    Species.objects.filter(id__in=orphan_ids, source=Species.SOURCE_ASSESSMENT).delete()
            messages.success(request, f'Assessment returned to pending. {deleted} sub category record(s) removed.')
        else:
            messages.error(request, 'Invalid action.')

        notify_assessment_refresh(action)

    return redirect('admin_assessments')


# ==================== ADMIN TRANSECT COORDINATE MANAGEMENT VIEWS ====================

@login_required
@admin_required
def admin_manage_transect_coords(request):
    """Admin: List barangays with transect coordinate counts."""
    barangays = Barangay.objects.select_related('municipality').annotate(
        coord_count=Count('barangay_transects'),
    ).order_by('municipality__name', 'name')
    return render(request, 'admin/transect_coords/index.html', {
        'barangays': barangays,
    })


@login_required
@admin_required
def admin_barangay_transect_coords(request, barangay_id):
    """Admin: View and manage transect coordinates for a specific barangay."""
    barangay = get_object_or_404(Barangay.objects.defer('boundary'), id=barangay_id)
    transect_coords = BarangayTransect.objects.filter(barangay=barangay).annotate(
        used_in_assessment=Exists(
            Transect.objects.filter(
                assessment__barangay=OuterRef('barangay'),
                shallow_start_lat=OuterRef('shallow_start_lat'),
                shallow_start_lng=OuterRef('shallow_start_lng'),
                shallow_end_lat=OuterRef('shallow_end_lat'),
                shallow_end_lng=OuterRef('shallow_end_lng'),
                deep_start_lat=OuterRef('deep_start_lat'),
                deep_start_lng=OuterRef('deep_start_lng'),
                deep_end_lat=OuterRef('deep_end_lat'),
                deep_end_lng=OuterRef('deep_end_lng'),
            )
        )
    ).order_by('pk')

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'add':
            def to_decimal(val):
                val = val.strip()
                if val == '':
                    return None
                from decimal import Decimal, InvalidOperation
                try:
                    return Decimal(val).quantize(Decimal('0.00000001'))
                except InvalidOperation:
                    return None

            fields = {
                'shallow_start_lat': request.POST.get('shallow_start_lat', ''),
                'shallow_start_lng': request.POST.get('shallow_start_lng', ''),
                'shallow_end_lat': request.POST.get('shallow_end_lat', ''),
                'shallow_end_lng': request.POST.get('shallow_end_lng', ''),
                'deep_start_lat': request.POST.get('deep_start_lat', ''),
                'deep_start_lng': request.POST.get('deep_start_lng', ''),
                'deep_end_lat': request.POST.get('deep_end_lat', ''),
                'deep_end_lng': request.POST.get('deep_end_lng', ''),
            }
            coord_errors = []
            for fname, val in fields.items():
                label = fname.replace('_', ' ').title()
                val = val.strip()
                if val == '':
                    coord_errors.append(f'{label} is required.')
                else:
                    try:
                        num = float(val)
                        if fname.endswith('_lat') and (num < -90 or num > 90):
                            coord_errors.append(f'{label} must be between -90 and 90.')
                        elif fname.endswith('_lng') and (num < -180 or num > 180):
                            coord_errors.append(f'{label} must be between -180 and 180.')
                    except (TypeError, ValueError):
                        coord_errors.append(f'{label} must be a valid number.')
            if coord_errors:
                messages.error(request, 'Invalid coordinates. ' + ' '.join(coord_errors))
                return redirect('admin_barangay_transect_coords', barangay_id=barangay.id)

            BarangayTransect.objects.create(
                barangay=barangay,
                shallow_start_lat=to_decimal(fields['shallow_start_lat']),
                shallow_start_lng=to_decimal(fields['shallow_start_lng']),
                shallow_end_lat=to_decimal(fields['shallow_end_lat']),
                shallow_end_lng=to_decimal(fields['shallow_end_lng']),
                deep_start_lat=to_decimal(fields['deep_start_lat']),
                deep_start_lng=to_decimal(fields['deep_start_lng']),
                deep_end_lat=to_decimal(fields['deep_end_lat']),
                deep_end_lng=to_decimal(fields['deep_end_lng']),
                source='manual',
            )
            messages.success(request, f'Reference coordinates added for {barangay.name}.')
            return redirect('admin_barangay_transect_coords', barangay_id=barangay.id)

        elif action == 'edit':
            btc_id = request.POST.get('transect_id')
            btc = get_object_or_404(BarangayTransect, id=btc_id, barangay=barangay)

            fields = {
                'shallow_start_lat': request.POST.get('shallow_start_lat', ''),
                'shallow_start_lng': request.POST.get('shallow_start_lng', ''),
                'shallow_end_lat': request.POST.get('shallow_end_lat', ''),
                'shallow_end_lng': request.POST.get('shallow_end_lng', ''),
                'deep_start_lat': request.POST.get('deep_start_lat', ''),
                'deep_start_lng': request.POST.get('deep_start_lng', ''),
                'deep_end_lat': request.POST.get('deep_end_lat', ''),
                'deep_end_lng': request.POST.get('deep_end_lng', ''),
            }
            coord_errors = []
            for fname, val in fields.items():
                label = fname.replace('_', ' ').title()
                val = val.strip()
                if val == '':
                    coord_errors.append(f'{label} is required.')
                else:
                    try:
                        num = float(val)
                        if fname.endswith('_lat') and (num < -90 or num > 90):
                            coord_errors.append(f'{label} must be between -90 and 90.')
                        elif fname.endswith('_lng') and (num < -180 or num > 180):
                            coord_errors.append(f'{label} must be between -180 and 180.')
                    except (TypeError, ValueError):
                        coord_errors.append(f'{label} must be a valid number.')
            if coord_errors:
                messages.error(request, 'Invalid coordinates. ' + ' '.join(coord_errors))
                return redirect('admin_barangay_transect_coords', barangay_id=barangay.id)

            def to_decimal(val):
                val = val.strip()
                if val == '':
                    return None
                from decimal import Decimal, InvalidOperation
                try:
                    return Decimal(val).quantize(Decimal('0.00000001'))
                except InvalidOperation:
                    return None

            btc.shallow_start_lat = to_decimal(fields['shallow_start_lat'])
            btc.shallow_start_lng = to_decimal(fields['shallow_start_lng'])
            btc.shallow_end_lat = to_decimal(fields['shallow_end_lat'])
            btc.shallow_end_lng = to_decimal(fields['shallow_end_lng'])
            btc.deep_start_lat = to_decimal(fields['deep_start_lat'])
            btc.deep_start_lng = to_decimal(fields['deep_start_lng'])
            btc.deep_end_lat = to_decimal(fields['deep_end_lat'])
            btc.deep_end_lng = to_decimal(fields['deep_end_lng'])
            btc.save()
            messages.success(request, f'Reference coordinates updated for {barangay.name}.')
            return redirect('admin_barangay_transect_coords', barangay_id=barangay.id)

        elif action == 'delete':
            btc_id = request.POST.get('transect_id')
            btc = get_object_or_404(BarangayTransect, id=btc_id, barangay=barangay)
            if btc.source == 'assessment' or btc.assessment_id or reference_used_in_any_assessment(btc):
                messages.error(request, 'This reference is linked to an assessment and cannot be deleted.')
            else:
                btc.delete()
                messages.success(request, f'Transect {btc.transect_number} deleted from {barangay.name}.')
            return redirect('admin_barangay_transect_coords', barangay_id=barangay.id)

    return render(request, 'admin/transect_coords/barangay.html', {
        'barangay': barangay,
        'transect_coords': transect_coords,
        'barangay_boundary': _location_boundary_json(barangay),
    })


# ==================== ADMIN LOCATION MANAGEMENT VIEWS ====================

def _apply_location_geometry(request, obj):
    """Read optional boundary geometry from an admin form onto `obj`.

    Sources, in priority order:
      1. `geometry_file`  — an uploaded GeoJSON file.
      2. `boundary_json` — a Polygon/MultiPolygon drawn (or pasted) on the map.
      3. `latitude`/`longitude` — a manual marker point.
    `boundary_clear` explicitly removes any existing geometry. If the admin
    provides nothing new, existing geometry is left untouched (so a plain name
    edit never wipes coordinates/boundary). Returns an error string on
    failure, or None on success.
    """
    boundary_json = request.POST.get('boundary_json', '').strip()
    boundary_clear = request.POST.get('boundary_clear', '').strip()
    lat_raw = request.POST.get('latitude', '').strip()
    lng_raw = request.POST.get('longitude', '').strip()
    geometry_file = request.FILES.get('geometry_file')

    if boundary_clear:
        obj.latitude = None
        obj.longitude = None
        obj.boundary = None
        obj.boundary_simple = None

    if geometry_file:
        try:
            boundary, lat, lng = parse_geometry_file(geometry_file)
        except ValueError as exc:
            return f'Invalid GeoJSON file: {exc}'
        obj.boundary = boundary
        apply_boundary_simple(obj)
        obj.latitude = lat
        obj.longitude = lng
        return None

    if boundary_json:
        try:
            geom = parse_manual_polygon(boundary_json)
        except ValueError as exc:
            return f'Invalid boundary: {exc}'
        lat, lng = centroid_of(geom)
        obj.boundary = geom
        apply_boundary_simple(obj)
        obj.latitude = lat
        obj.longitude = lng
        return None

    if lat_raw or lng_raw:
        if not lat_raw or not lng_raw:
            return 'Both latitude and longitude must be provided together.'
        try:
            lat = float(_parse_decimal(lat_raw, 'Latitude'))
            lng = float(_parse_decimal(lng_raw, 'Longitude'))
        except ValueError as exc:
            return str(exc)
        if not (-90 <= lat <= 90):
            return 'Latitude must be between -90 and 90.'
        if not (-180 <= lng <= 180):
            return 'Longitude must be between -180 and 180.'
        obj.latitude = lat
        obj.longitude = lng
        return None

    return None


@login_required
@admin_required
def admin_manage_municipalities(request, province_id):
    """Admin: List municipalities for a province."""
    province = get_object_or_404(Province, id=province_id)
    municipalities = province.municipalities.defer('boundary').annotate(
        barangay_count=Count('barangays', distinct=True),
        approved_assessment_count=Count('barangays__assessments', filter=Q(barangays__assessments__status='approved'), distinct=True),
        submitted_assessment_count=Count('barangays__assessments', filter=Q(barangays__assessments__status='submitted'), distinct=True),
        rejected_assessment_count=Count('barangays__assessments', filter=Q(barangays__assessments__status='rejected'), distinct=True),
        total_assessment_count=Count('barangays__assessments', distinct=True),
    ).order_by('name')
    return render(request, 'admin/locations/municipalities.html', {
        'province': province,
        'municipalities': municipalities,
        'all_provinces': Province.objects.defer('boundary').order_by('name'),
        'municipality_boundaries_json': {
            str(m.id): m.boundary_simple for m in municipalities if m.boundary_simple
        },
    })


@login_required
@admin_required
def admin_add_province(request):
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        if not name:
            messages.error(request, 'Province name is required.')
            return redirect('admin_manage_locations')
        if Province.objects.filter(name__iexact=name).exists():
            messages.error(request, f'Province "{name}" already exists.')
            return redirect('admin_manage_locations')
        province = Province(name=name)
        geo_error = _apply_location_geometry(request, province)
        if geo_error:
            messages.error(request, geo_error)
            return redirect('admin_manage_locations')
        province.save()
        cache.clear()
        messages.success(request, f'Province "{name}" added successfully.')
    return redirect('admin_manage_locations')


@login_required
@admin_required
def admin_edit_province(request, province_id):
    province = get_object_or_404(Province, id=province_id)
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        if not name:
            messages.error(request, 'Province name is required.')
            return redirect('admin_manage_locations')
        if Province.objects.filter(name__iexact=name).exclude(id=province_id).exists():
            messages.error(request, f'Province "{name}" already exists.')
            return redirect('admin_manage_locations')
        province.name = name
        geo_error = _apply_location_geometry(request, province)
        if geo_error:
            messages.error(request, geo_error)
            return redirect('admin_manage_locations')
        province.save()
        cache.clear()
        messages.success(request, f'Province updated to "{name}".')
    return redirect('admin_manage_locations')


def _delete_assessments_with_files(assessments):
    """Delete the given assessments along with any files they own.

    Location deletion is only allowed when no approved assessment references
    the location, but submitted/rejected assessments still exist and would
    otherwise trigger ``PROTECT``. They are removed here so the location can
    be deleted.
    """
    count = 0
    for assessment in assessments:
        if assessment.thesis_pdf:
            thesis_path = assessment.thesis_pdf.path if hasattr(assessment.thesis_pdf, 'path') else None
            if thesis_path and os.path.exists(thesis_path):
                try:
                    os.remove(thesis_path)
                except OSError:
                    pass
        for image in assessment.images.all():
            image_path = image.image.path if hasattr(image.image, 'path') else None
            if image_path and os.path.exists(image_path):
                try:
                    os.remove(image_path)
                except OSError:
                    pass
        for transect in assessment.transects.all():
            for field_name in ('shallow_excel', 'deep_excel'):
                field_file = getattr(transect, field_name)
                path = field_file.path if field_file and hasattr(field_file, 'path') else None
                if path and os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
        assessment.delete()
        count += 1
    return count


@login_required
@admin_required
def admin_delete_province(request, province_id):
    province = get_object_or_404(Province, id=province_id)
    if request.method == 'POST':
        name = province.name
        approved = Assessment.objects.filter(
            municipality__province=province, status='approved'
        )
        if approved.exists():
            messages.error(
                request,
                f'Cannot delete "{name}" — it has {approved.count()} approved '
                'assessment(s). Only locations without approved assessments '
                'can be deleted.'
            )
            return redirect('admin_manage_locations')
        with transaction.atomic():
            removed = _delete_assessments_with_files(
                Assessment.objects.filter(municipality__province=province)
            )
            province.delete()
        cache.clear()
        if removed:
            notify_assessment_refresh('delete')
        messages.success(request, f'Province "{name}" deleted.')
    return redirect('admin_manage_locations')


@login_required
@admin_required
def admin_bulk_delete_provinces(request):
    if request.method == 'POST':
        ids = request.POST.getlist('ids')
        if not ids:
            messages.warning(request, 'No provinces selected.')
            return redirect('admin_manage_locations')
        deleted = []
        skipped = []
        for pid in ids:
            try:
                p = Province.objects.get(id=pid)
            except Province.DoesNotExist:
                continue
            if p.municipalities.exists():
                skipped.append(p.name)
            else:
                deleted.append(p.name)
                p.delete()
        if deleted:
            cache.clear()
            messages.success(request, f'Deleted {len(deleted)} province(s): {", ".join(deleted)}.')
        if skipped:
            messages.warning(request, f'Skipped {len(skipped)} (contain municipalities): {", ".join(skipped)}.')
    return redirect('admin_manage_locations')


@login_required
@admin_required
def admin_manage_locations(request):
    """Admin: List all provinces with municipality/barangay counts."""
    muni_counts = dict(Municipality.objects.values_list('province_id').annotate(c=Count('id')))
    bgy_counts = dict(Barangay.objects.values_list('municipality__province_id').annotate(c=Count('id')))
    status_counts = {}
    for pid, status, cnt in Assessment.objects.values_list(
        'municipality__province_id', 'status'
    ).annotate(c=Count('id')):
        status_counts.setdefault(pid, {})[status] = cnt

    provinces = list(Province.objects.defer('boundary').order_by('name'))  # boundary_simple used in map data
    for p in provinces:
        p.municipality_count = muni_counts.get(p.id, 0)
        p.barangay_count = bgy_counts.get(p.id, 0)
        sc = status_counts.get(p.id, {})
        p.approved_assessment_count = sc.get('approved', 0)
        p.submitted_assessment_count = sc.get('submitted', 0)
        p.rejected_assessment_count = sc.get('rejected', 0)
        p.total_assessment_count = sum(sc.values())

    province_map_data = [
        {
            'id': p.id,
            'name': p.name,
            'lat': float(p.latitude) if p.latitude is not None else None,
            'lng': float(p.longitude) if p.longitude is not None else None,
            'boundary': p.boundary_simple,
            'municipalities': p.municipality_count,
            'barangays': p.barangay_count,
            'approved': p.approved_assessment_count,
            'submitted': p.submitted_assessment_count,
            'rejected': p.rejected_assessment_count,
            'total': p.total_assessment_count,
            'map_url': reverse('admin_location_map', args=['province', p.id]),
            'manage_url': reverse('admin_manage_municipalities', args=[p.id]),
        }
        for p in provinces
    ]

    return render(request, 'admin/locations/index.html', {
        'provinces': provinces,
        'province_map_data': province_map_data,
        'barangay_map_data': _assessed_barangays(Assessment.objects.all()),
    })


@login_required
@admin_required
def admin_add_municipality(request, province_id):
    """Admin: Add a new municipality to a province."""
    province = get_object_or_404(Province, id=province_id)
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        if not name:
            messages.error(request, 'Municipality name is required.')
            return redirect('admin_manage_municipalities', province_id=province_id)
        if Municipality.objects.filter(name__iexact=name, province=province).exists():
            messages.error(request, f'Municipality "{name}" already exists in {province.name}.')
            return redirect('admin_manage_municipalities', province_id=province_id)
        municipality = Municipality(name=name, province=province)
        geo_error = _apply_location_geometry(request, municipality)
        if geo_error:
            messages.error(request, geo_error)
            return redirect('admin_manage_municipalities', province_id=province_id)
        municipality.save()
        cache.clear()
        messages.success(request, f'Municipality "{name}" added successfully.')
        return redirect('admin_manage_municipalities', province_id=province_id)
    return redirect('admin_manage_municipalities', province_id=province_id)


@login_required
@admin_required
def admin_edit_municipality(request, municipality_id):
    """Admin: Edit a municipality."""
    municipality = get_object_or_404(Municipality, id=municipality_id)
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        if not name:
            messages.error(request, 'Municipality name is required.')
            return redirect('admin_manage_municipalities', province_id=municipality.province_id)
        if Municipality.objects.filter(name__iexact=name, province=municipality.province).exclude(id=municipality_id).exists():
            messages.error(request, f'Municipality "{name}" already exists in {municipality.province.name}.')
            return redirect('admin_manage_municipalities', province_id=municipality.province_id)
        municipality.name = name
        geo_error = _apply_location_geometry(request, municipality)
        if geo_error:
            messages.error(request, geo_error)
            return redirect('admin_manage_municipalities', province_id=municipality.province_id)
        municipality.save()
        cache.clear()
        messages.success(request, f'Municipality updated to "{name}".')
        return redirect('admin_manage_municipalities', province_id=municipality.province_id)
    return redirect('admin_manage_municipalities', province_id=municipality.province_id)


@login_required
@admin_required
def admin_delete_municipality(request, municipality_id):
    """Admin: Delete a municipality. Only allowed when it has no approved
    assessments. Submitted/rejected assessments are deleted with it."""
    municipality = get_object_or_404(Municipality, id=municipality_id)
    province_id = municipality.province_id
    if request.method == 'POST':
        name = municipality.name
        approved = Assessment.objects.filter(
            municipality=municipality, status='approved'
        )
        if approved.exists():
            messages.error(
                request,
                f'Cannot delete "{name}" — it has {approved.count()} approved '
                'assessment(s). Only locations without approved assessments '
                'can be deleted.'
            )
            return redirect('admin_manage_municipalities', province_id=province_id)
        with transaction.atomic():
            removed = _delete_assessments_with_files(
                Assessment.objects.filter(municipality=municipality)
            )
            municipality.delete()
        cache.clear()
        if removed:
            notify_assessment_refresh('delete')
        messages.success(request, f'Municipality "{name}" deleted.')
    return redirect('admin_manage_municipalities', province_id=province_id)


@login_required
@admin_required
def admin_bulk_delete_municipalities(request):
    """Admin: Bulk delete selected municipalities (skips those with any assessments)."""
    if request.method == 'POST':
        ids = request.POST.getlist('ids')
        province_id = request.POST.get('province_id')
        if not ids:
            messages.warning(request, 'No municipalities selected.')
            return redirect('admin_manage_municipalities', province_id=province_id)
        deleted = []
        skipped = []
        for mid in ids:
            try:
                m = Municipality.objects.get(id=mid)
            except Municipality.DoesNotExist:
                continue
            if m.assessments.exists():
                skipped.append(m.name)
            else:
                deleted.append(m.name)
                m.delete()
        if deleted:
            cache.clear()
            messages.success(request, f'Deleted {len(deleted)} municipality: {", ".join(deleted)}.')
        if skipped:
            messages.warning(request, f'Skipped {len(skipped)} (used in assessments): {", ".join(skipped)}.')
        if not province_id and deleted:
            first = Municipality.objects.first()
            if first:
                province_id = first.province_id
    return redirect('admin_manage_municipalities', province_id=province_id)


@login_required
@admin_required
def admin_move_municipality(request, municipality_id):
    """Admin: Move a municipality (and everything under it) to a different province.

    Since assessments never store their own province (it is always derived via
    municipality.province), simply re-pointing the municipality's province FK
    makes every barangay and assessment follow automatically.
    """
    municipality = get_object_or_404(Municipality, id=municipality_id)
    old_province_id = municipality.province_id
    if request.method == 'POST':
        new_province_id = request.POST.get('new_province_id')
        if not new_province_id:
            messages.error(request, 'Please select a province.')
            return redirect('admin_manage_municipalities', province_id=old_province_id)
        if int(new_province_id) == old_province_id:
            messages.error(request, f'{municipality.name} is already in {municipality.province.name}.')
            return redirect('admin_manage_municipalities', province_id=old_province_id)
        new_province = get_object_or_404(Province, id=new_province_id)
        if Municipality.objects.filter(name__iexact=municipality.name, province=new_province).exists():
            messages.error(request, f'A municipality named "{municipality.name}" already exists in {new_province.name}.')
            return redirect('admin_manage_municipalities', province_id=old_province_id)
        old_province_name = municipality.province.name
        with transaction.atomic():
            municipality.province = new_province
            municipality.save()
        cache.clear()
        messages.success(request, f'Municipality "{municipality.name}" moved from {old_province_name} to {new_province.name} with all its barangays and assessments.')
        return redirect('admin_manage_municipalities', province_id=new_province.id)
    return redirect('admin_manage_municipalities', province_id=old_province_id)


@login_required
@admin_required
def admin_manage_barangays(request, municipality_id):
    """Admin: List and manage barangays for a municipality, with transect coordinate management."""
    municipality = get_object_or_404(Municipality, id=municipality_id)
    barangays = municipality.barangays.defer('boundary').annotate(
        coord_count=Count('barangay_transects', distinct=True),
        approved_assessment_count=Count('assessments', filter=Q(assessments__status='approved'), distinct=True),
        submitted_assessment_count=Count('assessments', filter=Q(assessments__status='submitted'), distinct=True),
        rejected_assessment_count=Count('assessments', filter=Q(assessments__status='rejected'), distinct=True),
        total_assessment_count=Count('assessments', distinct=True),
    ).order_by('name')

    # Pre-fetch transect coords for each barangay
    all_transects = list(BarangayTransect.objects.filter(
        barangay__municipality=municipality
    ).annotate(
        used_in_assessment=Exists(
            Transect.objects.filter(
                assessment__barangay=OuterRef('barangay'),
                shallow_start_lat=OuterRef('shallow_start_lat'),
                shallow_start_lng=OuterRef('shallow_start_lng'),
                shallow_end_lat=OuterRef('shallow_end_lat'),
                shallow_end_lng=OuterRef('shallow_end_lng'),
                deep_start_lat=OuterRef('deep_start_lat'),
                deep_start_lng=OuterRef('deep_start_lng'),
                deep_end_lat=OuterRef('deep_end_lat'),
                deep_end_lng=OuterRef('deep_end_lng'),
            )
        )
    ).order_by('pk'))
    transect_coords = {}
    for btc in all_transects:
        transect_coords.setdefault(btc.barangay_id, []).append(btc)

    # Build per-barangay list for template (avoids dict key lookup issue)
    barangay_data = []
    for b in barangays:
        barangay_data.append({
            'barangay': b,
            'coords': transect_coords.get(b.id, []),
        })

    # Build JSON for JS map init
    transect_data_json = {}
    for btc in all_transects:
        bid = str(btc.barangay_id)
        transect_data_json.setdefault(bid, []).append({
            'id': btc.id,
            'sLat': float(btc.shallow_start_lat) if btc.shallow_start_lat else None,
            'sLng': float(btc.shallow_start_lng) if btc.shallow_start_lng else None,
            'eLat': float(btc.shallow_end_lat) if btc.shallow_end_lat else None,
            'eLng': float(btc.shallow_end_lng) if btc.shallow_end_lng else None,
            'dSLat': float(btc.deep_start_lat) if btc.deep_start_lat else None,
            'dSLng': float(btc.deep_start_lng) if btc.deep_start_lng else None,
            'dELat': float(btc.deep_end_lat) if btc.deep_end_lat else None,
            'dELng': float(btc.deep_end_lng) if btc.deep_end_lng else None,
        })

    # Handle transect coordinate POST actions
    if request.method == 'POST':
        post_action = request.POST.get('transect_action')
        brgy_id = request.POST.get('barangay_id')

        if post_action == 'add_transect':
            barangay = get_object_or_404(Barangay, id=brgy_id, municipality=municipality)

            def to_decimal(val):
                val = (val or '').strip()
                if val == '':
                    return None
                from decimal import Decimal, InvalidOperation
                try:
                    return Decimal(val).quantize(Decimal('0.00000001'))
                except InvalidOperation:
                    return None

            fields = {
                'shallow_start_lat': request.POST.get('shallow_start_lat', ''),
                'shallow_start_lng': request.POST.get('shallow_start_lng', ''),
                'shallow_end_lat': request.POST.get('shallow_end_lat', ''),
                'shallow_end_lng': request.POST.get('shallow_end_lng', ''),
                'deep_start_lat': request.POST.get('deep_start_lat', ''),
                'deep_start_lng': request.POST.get('deep_start_lng', ''),
                'deep_end_lat': request.POST.get('deep_end_lat', ''),
                'deep_end_lng': request.POST.get('deep_end_lng', ''),
            }
            coord_errors = []
            for fname, val in fields.items():
                label = fname.replace('_', ' ').title()
                val = val.strip()
                if val == '':
                    coord_errors.append(f'{label} is required.')
                else:
                    try:
                        num = float(val)
                        if fname.endswith('_lat') and (num < -90 or num > 90):
                            coord_errors.append(f'{label} must be between -90 and 90.')
                        elif fname.endswith('_lng') and (num < -180 or num > 180):
                            coord_errors.append(f'{label} must be between -180 and 180.')
                    except (TypeError, ValueError):
                        coord_errors.append(f'{label} must be a valid number.')
            if coord_errors:
                messages.error(request, 'Invalid coordinates. ' + ' '.join(coord_errors))
                return redirect('admin_manage_barangays', municipality_id=municipality_id)

            BarangayTransect.objects.create(
                barangay=barangay,
                shallow_start_lat=to_decimal(fields['shallow_start_lat']),
                shallow_start_lng=to_decimal(fields['shallow_start_lng']),
                shallow_end_lat=to_decimal(fields['shallow_end_lat']),
                shallow_end_lng=to_decimal(fields['shallow_end_lng']),
                deep_start_lat=to_decimal(fields['deep_start_lat']),
                deep_start_lng=to_decimal(fields['deep_start_lng']),
                deep_end_lat=to_decimal(fields['deep_end_lat']),
                deep_end_lng=to_decimal(fields['deep_end_lng']),
                source='manual',
            )
            messages.success(request, f'Reference coordinates added for {barangay.name}.')
            return redirect('admin_manage_barangays', municipality_id=municipality_id)

        elif post_action == 'edit_transect':
            btc_id = request.POST.get('transect_id')
            btc = get_object_or_404(BarangayTransect, id=btc_id, barangay__municipality=municipality)
            if btc.source == 'assessment':
                messages.error(request, 'This reference is from an approved assessment and cannot be edited.')
                return redirect('admin_manage_barangays', municipality_id=municipality_id)

            def to_decimal(val):
                val = (val or '').strip()
                if val == '':
                    return None
                from decimal import Decimal, InvalidOperation
                try:
                    return Decimal(val).quantize(Decimal('0.00000001'))
                except InvalidOperation:
                    return None

            fields = {
                'shallow_start_lat': request.POST.get('shallow_start_lat', ''),
                'shallow_start_lng': request.POST.get('shallow_start_lng', ''),
                'shallow_end_lat': request.POST.get('shallow_end_lat', ''),
                'shallow_end_lng': request.POST.get('shallow_end_lng', ''),
                'deep_start_lat': request.POST.get('deep_start_lat', ''),
                'deep_start_lng': request.POST.get('deep_start_lng', ''),
                'deep_end_lat': request.POST.get('deep_end_lat', ''),
                'deep_end_lng': request.POST.get('deep_end_lng', ''),
            }
            coord_errors = []
            for fname, val in fields.items():
                label = fname.replace('_', ' ').title()
                val = val.strip()
                if val == '':
                    coord_errors.append(f'{label} is required.')
                else:
                    try:
                        num = float(val)
                        if fname.endswith('_lat') and (num < -90 or num > 90):
                            coord_errors.append(f'{label} must be between -90 and 90.')
                        elif fname.endswith('_lng') and (num < -180 or num > 180):
                            coord_errors.append(f'{label} must be between -180 and 180.')
                    except (TypeError, ValueError):
                        coord_errors.append(f'{label} must be a valid number.')
            if coord_errors:
                messages.error(request, 'Invalid coordinates. ' + ' '.join(coord_errors))
                return redirect('admin_manage_barangays', municipality_id=municipality_id)

            btc.shallow_start_lat = to_decimal(fields['shallow_start_lat'])
            btc.shallow_start_lng = to_decimal(fields['shallow_start_lng'])
            btc.shallow_end_lat = to_decimal(fields['shallow_end_lat'])
            btc.shallow_end_lng = to_decimal(fields['shallow_end_lng'])
            btc.deep_start_lat = to_decimal(fields['deep_start_lat'])
            btc.deep_start_lng = to_decimal(fields['deep_start_lng'])
            btc.deep_end_lat = to_decimal(fields['deep_end_lat'])
            btc.deep_end_lng = to_decimal(fields['deep_end_lng'])
            btc.save()
            messages.success(request, f'Reference coordinates updated for {btc.barangay.name}.')
            return redirect('admin_manage_barangays', municipality_id=municipality_id)

        elif post_action == 'delete_transect':
            btc_id = request.POST.get('transect_id')
            btc = get_object_or_404(BarangayTransect, id=btc_id, barangay__municipality=municipality)
            if btc.source == 'assessment' or btc.assessment_id or reference_used_in_any_assessment(btc):
                messages.error(request, 'This reference is linked to an assessment and cannot be deleted.')
                return redirect('admin_manage_barangays', municipality_id=municipality_id)
            btc.delete()
            messages.success(request, f'Reference coordinates deleted from {btc.barangay.name}.')
            return redirect('admin_manage_barangays', municipality_id=municipality_id)

    return render(request, 'admin/locations/barangays.html', {
        'municipality': municipality,
        'barangays': barangays,
        'barangay_data': barangay_data,
        'all_transects': all_transects,
        'all_municipalities': Municipality.objects.select_related('province').defer('boundary').order_by('province__name', 'name'),
        'transect_data_json': transect_data_json,
        'barangay_boundaries_json': {str(b.id): b.boundary_simple for b in barangays if b.boundary_simple},
    })


@login_required
@admin_required
def admin_location_map(request, loc_type, loc_id):
    """Admin: map view of a single location (province / municipality / barangay).

    Shows the location's stored boundary polygon and coordinates, plus its
    child locations and (for a barangay) its reference transect lines.
    """
    loc_type = str(loc_type).lower()
    model = {
        'province': Province,
        'municipality': Municipality,
        'barangay': Barangay,
    }.get(loc_type)
    if model is None:
        raise Http404
    obj = get_object_or_404(model.objects.defer('boundary'), id=loc_id)
    self_boundary = obj.boundary_simple or obj.boundary

    def point(o):
        if o.latitude is not None and o.longitude is not None:
            return [float(o.latitude), float(o.longitude)]
        return None

    def tref(t):
        return {
            'sLat': float(t.shallow_start_lat) if t.shallow_start_lat else None,
            'sLng': float(t.shallow_start_lng) if t.shallow_start_lng else None,
            'eLat': float(t.shallow_end_lat) if t.shallow_end_lat else None,
            'eLng': float(t.shallow_end_lng) if t.shallow_end_lng else None,
            'dSLat': float(t.deep_start_lat) if t.deep_start_lat else None,
            'dSLng': float(t.deep_start_lng) if t.deep_start_lng else None,
            'dELat': float(t.deep_end_lat) if t.deep_end_lat else None,
            'dELng': float(t.deep_end_lng) if t.deep_end_lng else None,
        }


    def crumb(label, url_name=None, *args):
        return {
            'label': label,
            'href': reverse(url_name, args=args) if url_name else '',
        }

    breadcrumb = []
    if loc_type == 'province':
        breadcrumb = [crumb('Locations', 'admin_manage_locations'), crumb(obj.name)]
    elif loc_type == 'municipality':
        breadcrumb = [
            crumb('Locations', 'admin_manage_locations'),
            crumb(obj.province.name, 'admin_manage_municipalities', obj.province_id),
            crumb(obj.name),
        ]
    else:
        breadcrumb = [
            crumb('Locations', 'admin_manage_locations'),
            crumb(obj.municipality.province.name, 'admin_manage_municipalities', obj.municipality.province_id),
            crumb(obj.municipality.name, 'admin_manage_barangays', obj.municipality_id),
            crumb(obj.name),
        ]

    # Children for the info panel + map markers
    children = []
    if loc_type == 'province':
        for m in obj.municipalities.annotate(
            barangay_count=Count('barangays', distinct=True),
            approved_assessment_count=Count('barangays__assessments', filter=Q(barangays__assessments__status='approved'), distinct=True),
        ).defer('boundary').order_by('name'):
            children.append({
                'id': m.id,
                'name': m.name,
                'lat_lng': point(m),
                'boundary': m.boundary_simple or m.boundary,
                'label': 'Municipality',
                'barangay_count': m.barangay_count,
                'approved': m.approved_assessment_count,
                'manage_url': reverse('admin_manage_barangays', args=[m.id]),
                'view_url': reverse('admin_location_map', args=['municipality', m.id]),
            })
    elif loc_type == 'municipality':
        btrefs = {}
        for t in Transect.objects.filter(
            assessment__status='approved',
            assessment__barangay__municipality=obj,
        ).order_by('assessment__barangay_id', 'pk'):
            btrefs.setdefault(t.assessment.barangay_id, []).append(tref(t))
        for b in obj.barangays.annotate(
            coord_count=Count('barangay_transects', distinct=True),
            approved_assessment_count=Count('assessments', filter=Q(assessments__status='approved'), distinct=True),
        ).defer('boundary').order_by('name'):
            children.append({
                'id': b.id,
                'name': b.name,
                'lat_lng': point(b),
                'boundary': b.boundary_simple or b.boundary,
                'label': 'Barangay',
                'coord_count': b.coord_count,
                'approved': b.approved_assessment_count,
                'refs': btrefs.get(b.id, []),
                'manage_url': reverse('admin_manage_barangays', args=[obj.id]),
                'view_url': reverse('admin_location_map', args=['barangay', b.id]),
            })

    # Reference transect lines for a barangay
    refs = []
    if loc_type == 'barangay':
        for t in obj.barangay_transects.order_by('pk'):
            refs.append(tref(t))

    # Fallback center: this location's point, else average of children points
    center = point(obj)
    if not center:
        pts = [c['lat_lng'] for c in children if c['lat_lng']]
        if pts:
            center = [round(sum(p[0] for p in pts) / len(pts), 6), round(sum(p[1] for p in pts) / len(pts), 6)]

    boundary_type = ''
    if self_boundary:
        boundary_type = self_boundary.get('type', '')

    map_data = {
        'type': loc_type,
        'name': obj.name,
        'boundary': self_boundary,
        'center': center,
        'children': [
            {
                'id': c['id'],
                'name': c['name'],
                'label': c['label'],
                'countLabel': ('%d barangays' % c['barangay_count']) if loc_type == 'province' else ('%d refs' % c['coord_count']),
                'approved': c['approved'],
                'lat': c['lat_lng'][0] if c['lat_lng'] else None,
                'lng': c['lat_lng'][1] if c['lat_lng'] else None,
                'boundary': c['boundary'],
                'refs': c.get('refs', []),
                'manageUrl': c.get('manage_url', ''),
                'viewUrl': c.get('view_url', ''),
            }
            for c in children
        ],
        'refs': refs,
    }

    if loc_type == 'province':
        stats = {
            'first_label': 'Municipalities',
            'first_count': len(children),
            'second_label': 'Barangays',
            'second_count': sum(c['barangay_count'] for c in children),
        }
    elif loc_type == 'municipality':
        stats = {
            'first_label': 'Barangays',
            'first_count': len(children),
            'second_label': 'Reference coordinates',
            'second_count': sum(c['coord_count'] for c in children),
        }
    else:
        stats = {
            'first_label': 'Reference coordinates',
            'first_count': len(refs),
            'second_label': '',
            'second_count': 0,
        }
    if loc_type == 'barangay':
        stats['approved'] = obj.assessments.filter(status='approved').count()
    else:
        stats['approved'] = sum(c['approved'] for c in children)
    stats['boundary_type'] = boundary_type
    stats['has_center'] = point(obj) is not None

    return render(request, 'admin/locations/location_map.html', {
        'loc_type': loc_type,
        'obj': obj,
        'boundary_type': boundary_type,
        'center': center,
        'children': children,
        'refs': refs,
        'breadcrumb': breadcrumb,
        'map_data': map_data,
        'stats': stats,
        'kind_label': {'province': 'Province', 'municipality': 'Municipality', 'barangay': 'Barangay'}[loc_type],
        'child_label': {'province': 'Municipalities', 'municipality': 'Barangays', 'barangay': 'Reference Coordinates'}[loc_type],
    })


@login_required
@admin_required
def admin_location_boundary(request, loc_type, loc_id):
    """Admin: full-resolution boundary GeoJSON for a single location.

    Used by the map page's edit editor, which loads it on demand (the full
    geometry is far too large to embed in the page).
    """
    model = {
        'province': Province,
        'municipality': Municipality,
        'barangay': Barangay,
    }.get(str(loc_type).lower())
    if model is None:
        raise Http404
    obj = get_object_or_404(model, id=loc_id)
    response = JsonResponse({'boundary': obj.boundary})
    response['Cache-Control'] = 'no-store'
    return response


@login_required
@admin_required
def admin_add_barangay(request, municipality_id):
    """Admin: Add a barangay to a municipality."""
    municipality = get_object_or_404(Municipality, id=municipality_id)
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        if not name:
            messages.error(request, 'Barangay name is required.')
            return redirect('admin_manage_barangays', municipality_id=municipality_id)
        if Barangay.objects.filter(name__iexact=name, municipality=municipality).exists():
            messages.error(request, f'Barangay "{name}" already exists in {municipality.name}.')
            return redirect('admin_manage_barangays', municipality_id=municipality_id)
        barangay = Barangay(name=name, municipality=municipality)
        geo_error = _apply_location_geometry(request, barangay)
        if geo_error:
            messages.error(request, geo_error)
            return redirect('admin_manage_barangays', municipality_id=municipality_id)
        barangay.save()
        cache.clear()
        messages.success(request, f'Barangay "{name}" added to {municipality.name}.')
    return redirect('admin_manage_barangays', municipality_id=municipality_id)


@login_required
@admin_required
def admin_edit_barangay(request, barangay_id):
    """Admin: Edit a barangay."""
    barangay = get_object_or_404(Barangay, id=barangay_id)
    municipality_id = barangay.municipality_id
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        if not name:
            messages.error(request, 'Barangay name is required.')
            return redirect('admin_manage_barangays', municipality_id=municipality_id)
        if Barangay.objects.filter(name__iexact=name, municipality=barangay.municipality).exclude(id=barangay_id).exists():
            messages.error(request, f'Barangay "{name}" already exists in {barangay.municipality.name}.')
            return redirect('admin_manage_barangays', municipality_id=municipality_id)
        barangay.name = name
        geo_error = _apply_location_geometry(request, barangay)
        if geo_error:
            messages.error(request, geo_error)
            return redirect('admin_manage_barangays', municipality_id=municipality_id)
        barangay.save()
        cache.clear()
        messages.success(request, f'Barangay updated to "{name}".')
    return redirect('admin_manage_barangays', municipality_id=municipality_id)


@login_required
@admin_required
def admin_delete_barangay(request, barangay_id):
    """Admin: Delete a barangay. Only allowed when it has no approved
    assessments. Submitted/rejected assessments are deleted with it."""
    barangay = get_object_or_404(Barangay, id=barangay_id)
    municipality_id = barangay.municipality_id
    if request.method == 'POST':
        name = barangay.name
        approved = Assessment.objects.filter(barangay=barangay, status='approved')
        if approved.exists():
            messages.error(
                request,
                f'Cannot delete "{name}" — it has {approved.count()} approved '
                'assessment(s). Only locations without approved assessments '
                'can be deleted.'
            )
            return redirect('admin_manage_barangays', municipality_id=municipality_id)
        with transaction.atomic():
            removed = _delete_assessments_with_files(
                Assessment.objects.filter(barangay=barangay)
            )
            barangay.delete()
        cache.clear()
        if removed:
            notify_assessment_refresh('delete')
        messages.success(request, f'Barangay "{name}" deleted.')
    return redirect('admin_manage_barangays', municipality_id=municipality_id)


@login_required
@admin_required
def admin_bulk_delete_barangays(request, municipality_id):
    """Admin: Bulk delete selected barangays (skips those with any assessments)."""
    if request.method == 'POST':
        ids = request.POST.getlist('ids')
        if not ids:
            messages.warning(request, 'No barangays selected.')
            return redirect('admin_manage_barangays', municipality_id=municipality_id)
        deleted = []
        skipped = []
        for bid in ids:
            try:
                b = Barangay.objects.get(id=bid, municipality_id=municipality_id)
            except Barangay.DoesNotExist:
                continue
            if b.assessments.exists():
                skipped.append(b.name)
            else:
                deleted.append(b.name)
                b.delete()
        if deleted:
            cache.clear()
            messages.success(request, f'Deleted {len(deleted)} barangay(s): {", ".join(deleted)}.')
        if skipped:
            messages.warning(request, f'Skipped {len(skipped)} (used in assessments): {", ".join(skipped)}.')
    return redirect('admin_manage_barangays', municipality_id=municipality_id)


@login_required
@admin_required
def admin_move_barangay(request, barangay_id):
    """Admin: Move a barangay to a different municipality.

    The barangay's municipality FK is re-pointed, and every assessment tied to
    that barangay is re-pointed to the new municipality too (the assessment
    stores its municipality directly, so it must be kept in sync). The province
    follows automatically since it derives from municipality.province.
    """
    barangay = get_object_or_404(Barangay, id=barangay_id)
    old_municipality_id = barangay.municipality_id
    if request.method == 'POST':
        new_municipality_id = request.POST.get('new_municipality_id')
        if not new_municipality_id:
            messages.error(request, 'Please select a municipality.')
            return redirect('admin_manage_barangays', municipality_id=old_municipality_id)
        if int(new_municipality_id) == old_municipality_id:
            messages.error(request, f'{barangay.name} is already in {barangay.municipality.name}.')
            return redirect('admin_manage_barangays', municipality_id=old_municipality_id)
        new_municipality = get_object_or_404(Municipality, id=new_municipality_id)
        if Barangay.objects.filter(name__iexact=barangay.name, municipality=new_municipality).exists():
            messages.error(request, f'A barangay named "{barangay.name}" already exists in {new_municipality.name}.')
            return redirect('admin_manage_barangays', municipality_id=old_municipality_id)
        old_municipality_name = barangay.municipality.name
        with transaction.atomic():
            barangay.municipality = new_municipality
            barangay.save()
            assessment_count = Assessment.objects.filter(barangay=barangay).update(municipality=new_municipality)
        cache.clear()
        messages.success(request,
            f'Barangay "{barangay.name}" moved from {old_municipality_name} to {new_municipality.name} '
            f'({new_municipality.province.name}). {assessment_count} assessment(s) updated to follow it.')
        return redirect('admin_manage_barangays', municipality_id=old_municipality_id)
    return redirect('admin_manage_barangays', municipality_id=old_municipality_id)


# ==================== ADMIN SPECIES MANAGEMENT VIEWS ====================

@login_required
@admin_required
def admin_manage_species(request):
    """Admin: List all families (major categories) with species counts."""
    families = (
        Species.objects.values('major_category')
        .annotate(species_count=Count('id'))
        .order_by('major_category')
    )
    families = [
        {**f, 'display_major_category': Species._sentence_case(f['major_category'])}
        for f in families
    ]
    in_use_families = set(
        TransectSpecies.objects.filter(
            transect__assessment__status='approved'
        ).values_list('species__major_category', flat=True).distinct()
    )
    return render(request, 'admin/species/index.html', {
        'families': families,
        'in_use_families': in_use_families,
        'total_species': Species.objects.count(),
    })


@login_required
@admin_required
def admin_add_family(request):
    """Admin: Add a new family (major category)."""
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        if not name:
            messages.error(request, 'Family name is required.')
            return redirect('admin_manage_species')
        if Species.objects.filter(major_category__iexact=name).exists():
            messages.error(request, f'Family "{name}" already exists.')
            return redirect('admin_manage_species')
        code = request.POST.get('code', '').strip()
        sub = request.POST.get('sub_category', '').strip()
        sub_category = sub.strip().upper() if sub else f'OTHER {name.upper()}'
        _clear_species_aliases(sub_category, name.upper())
        if sub:
            Species.objects.create(sub_category=sub_category, major_category=name.upper(), code=code)
        else:
            Species.objects.create(sub_category=sub_category, major_category=name.upper(), code=code or name[:3].upper())
        messages.success(request, f'Family "{name.upper()}" created with initial coral life form.')
    return redirect('admin_manage_species')


def _family_species_redirect(family_name):
    """Redirect back to a family's coral life form page (uses ?name=)."""
    return redirect(f"{reverse('admin_manage_family_species')}?name={quote(family_name)}")


@login_required
@admin_required
def admin_edit_family(request, family_name):
    """Admin: Rename a coral family (major category).

    The name is stored on every Species row in the family, and assessments
    reference those rows by foreign key, so renaming propagates to every
    assessment (including approved ones) automatically.
    """
    if request.method == 'POST':
        new_name = request.POST.get('name', '').strip().upper()
        old_name = family_name.strip().upper()
        if not new_name:
            messages.error(request, 'Family name is required.')
            return redirect('admin_manage_species')
        if new_name == old_name:
            messages.info(request, 'No changes made.')
            return redirect('admin_manage_species')
        if Species.objects.filter(major_category__iexact=new_name).exclude(
            major_category__iexact=old_name
        ).exists():
            messages.error(request, f'Family "{new_name}" already exists.')
            return redirect('admin_manage_species')
        with transaction.atomic():
            species_rows = list(Species.objects.filter(major_category__iexact=family_name))
            for sp in species_rows:
                _clear_species_aliases(sp.sub_category, new_name)
            updated = Species.objects.filter(major_category__iexact=family_name).update(
                major_category=new_name
            )
            for sp in species_rows:
                sp.major_category = new_name
                _record_species_rename(sp, sp.sub_category, old_name)
        if updated:
            messages.success(
                request,
                f'Family renamed to "{new_name}". {updated} coral life form(s) updated '
                f'across all assessments.'
            )
        else:
            messages.error(request, f'Family "{family_name}" was not found.')
    return redirect('admin_manage_species')


@login_required
@admin_required
def admin_manage_family_species(request):
    """Admin: Manage species within a family."""
    family_name = request.GET.get('name', '')
    if not family_name:
        first = Species.objects.filter(major_category__iexact=request.GET.get('name', '')).first()
        return redirect('admin_manage_species')

    species_list = Species.objects.filter(major_category__iexact=family_name).order_by('sub_category')
    used_species_ids = set(
        TransectSpecies.objects.filter(
            transect__assessment__status='approved'
        ).values_list('species_id', flat=True).distinct()
    )
    return render(request, 'admin/species/family_species.html', {
        'family_name': family_name,
        'display_family': Species._sentence_case(family_name),
        'species_list': species_list,
        'species_count': species_list.count(),
        'used_species_ids': used_species_ids,
    })


@login_required
@admin_required
def admin_add_species(request, family_name):
    """Admin: Add a species to a family."""
    if request.method == 'POST':
        sub_category = request.POST.get('sub_category', '').strip()
        code = request.POST.get('code', '').strip()
        if not sub_category:
            messages.error(request, 'Coral life form name is required.')
            return _family_species_redirect(family_name)
        sub_category = sub_category.strip().upper()
        if Species.objects.filter(sub_category__iexact=sub_category, major_category__iexact=family_name).exists():
            messages.error(request, f'Coral life form "{sub_category}" already exists in {family_name}.')
            return _family_species_redirect(family_name)
        _clear_species_aliases(sub_category, family_name)
        Species.objects.create(sub_category=sub_category, major_category=family_name.strip().upper(), code=code)
        messages.success(request, f'Coral life form "{sub_category}" added to {family_name.upper()}.')
    return _family_species_redirect(family_name)


@login_required
@admin_required
def admin_edit_species(request, species_id):
    """Admin: Edit a species."""
    species = get_object_or_404(Species, id=species_id)
    family_name = species.major_category
    if request.method == 'POST':
        sub_category = request.POST.get('sub_category', '').strip()
        code = request.POST.get('code', '').strip()
        if not sub_category:
            messages.error(request, 'Coral life form name is required.')
            return _family_species_redirect(family_name)
        sub_category = sub_category.strip().upper()
        if Species.objects.filter(sub_category__iexact=sub_category, major_category__iexact=family_name).exclude(id=species_id).exists():
            messages.error(request, f'Coral life form "{sub_category}" already exists in {family_name}.')
            return _family_species_redirect(family_name)
        old_sub_category = species.sub_category
        old_major_category = species.major_category
        with transaction.atomic():
            _clear_species_aliases(sub_category, family_name)
            species.sub_category = sub_category
            species.major_category = family_name.strip().upper()
            species.code = code
            species.save()
            _record_species_rename(species, old_sub_category, old_major_category)
        messages.success(
            request,
            f'Coral life form updated to "{sub_category}". All assessments using it were updated.'
        )
    return _family_species_redirect(family_name)


@login_required
@admin_required
def admin_delete_species(request, species_id):
    """Admin: Delete a species."""
    species = get_object_or_404(Species, id=species_id)
    family_name = species.major_category
    if request.method == 'POST':
        name = str(species)
        has_approved = TransectSpecies.objects.filter(
            species=species, transect__assessment__status='approved'
        ).exists()
        if has_approved:
            messages.error(request, f'Cannot delete "{name}" — it is used in an approved assessment.')
            return _family_species_redirect(family_name)
        species.delete()
        messages.success(request, f'Coral life form "{name}" deleted.')
    return _family_species_redirect(family_name)


@login_required
@admin_required
def admin_delete_family(request, family_name):
    """Admin: Delete an entire family and all its species."""
    if request.method == 'POST':
        species_in_family = Species.objects.filter(major_category__iexact=family_name)
        has_approved = TransectSpecies.objects.filter(
            species__in=species_in_family, transect__assessment__status='approved'
        ).exists()
        if has_approved:
            messages.error(request, f'Cannot delete family "{family_name}" — some coral life forms are used in approved assessments.')
            return redirect('admin_manage_species')
        count = species_in_family.count()
        species_in_family.delete()
        messages.success(request, f'Family "{family_name}" and {count} coral life forms deleted.')
    return redirect('admin_manage_species')


# ==================== CURATOR ASSESSMENT REVIEW VIEWS ====================

@login_required
@curator_required
def _curator_assessments_filter_context(request):
    """Return the paginated/filtered assessments context shared by the full page
    and the AJAX results partial for the curator. Keeps server-side filtering in one place."""
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger

    assessments = Assessment.objects.select_related(
        'municipality', 'barangay', 'uploaded_by', 'reviewed_by'
    ).prefetch_related('transects').all()

    status_filter = request.GET.get('status', '')
    search_query = request.GET.get('search', '')
    municipality_filter = request.GET.get('municipality', '')
    province_filter = request.GET.get('province', '')
    date_from = request.GET.get('date_from', '')
    date_to = request.GET.get('date_to', '')
    sort_by = request.GET.get('sort', '-assessment_date')

    if not province_filter:
        municipality_filter = ''
    elif municipality_filter and not Municipality.objects.filter(id=municipality_filter, province__id=province_filter).exists():
        municipality_filter = ''

    ALLOWED_SORTS = {
        'assessment_date': 'assessment_date',
        '-assessment_date': '-assessment_date',
        'id': 'id',
        '-id': '-id',
        'barangay': 'barangay__name',
        '-barangay': '-barangay__name',
        'municipality': 'municipality__name',
        '-municipality': '-municipality__name',
        'uploaded_by': 'uploaded_by__email',
        '-uploaded_by': '-uploaded_by__email',
        'status': 'status',
        '-status': '-status',
        'coral_cover': 'overall_coral_cover',
        '-coral_cover': '-overall_coral_cover',
        'transects': 'transect_count',
    }
    if sort_by in ALLOWED_SORTS:
        if sort_by == 'transects':
            assessments = assessments.annotate(transect_count=Count('transects')).order_by('-transect_count')
        else:
            assessments = assessments.order_by(ALLOWED_SORTS[sort_by])
    else:
        assessments = assessments.order_by('-assessment_date')

    if status_filter:
        assessments = assessments.filter(status=status_filter)
    if municipality_filter and province_filter:
        assessments = assessments.filter(municipality__id=municipality_filter)
    if province_filter:
        assessments = assessments.filter(municipality__province__id=province_filter)
    if date_from:
        try:
            assessments = assessments.filter(assessment_date__gte=date_from)
        except (ValueError, TypeError):
            pass
    if date_to:
        try:
            assessments = assessments.filter(assessment_date__lte=date_to)
        except (ValueError, TypeError):
            pass
    if search_query:
        assessments = assessments.filter(
            Q(barangay__name__icontains=search_query) |
            Q(municipality__name__icontains=search_query) |
            Q(municipality__province__name__icontains=search_query) |
            Q(uploaded_by__email__icontains=search_query) |
            Q(uploaded_by__first_name__icontains=search_query) |
            Q(uploaded_by__last_name__icontains=search_query)
        ).distinct()

    total_count = assessments.count()

    # Paginate with a user-selectable page size.
    per_page_options = [10, 25, 50, 100]
    try:
        per_page = int(request.GET.get('per_page', per_page_options[0]))
    except (ValueError, TypeError):
        per_page = per_page_options[0]
    if per_page not in per_page_options:
        per_page = per_page_options[0]

    paginator = Paginator(assessments, per_page)
    page = request.GET.get('page', 1)
    try:
        assessments_page = paginator.page(page)
    except PageNotAnInteger:
        assessments_page = paginator.page(1)
    except EmptyPage:
        assessments_page = paginator.page(paginator.num_pages)

    stats = {
        'total': Assessment.objects.count(),
        'submitted': Assessment.objects.filter(status='submitted').count(),
        'approved': Assessment.objects.filter(status='approved').count(),
        'rejected': Assessment.objects.filter(status='rejected').count(),
    }

    return {
        'assessments': assessments_page,
        'page_obj': assessments_page,
        'status_filter': status_filter,
        'search_query': search_query,
        'municipality_filter': municipality_filter,
        'province_filter': province_filter,
        'date_from': date_from,
        'date_to': date_to,
        'sort_by': sort_by,
        'total_count': total_count,
        'per_page': per_page,
        'per_page_str': str(per_page),
        'per_page_options': per_page_options,
        'stats': stats,
    }


@login_required
@curator_required
def curator_assessments(request):
    """Curator: List all assessments with filters, sorting, and search."""
    context = _curator_assessments_filter_context(request)

    # Only id/name are used in the template - defer the heavy GeoJSON columns
    # and prefetch municipalities to avoid an N+1 (one query per province).
    municipalities = Municipality.objects.defer('boundary', 'boundary_simple').order_by('name')
    provinces = (
        Province.objects.defer('boundary', 'boundary_simple')
        .prefetch_related(Prefetch(
            'municipalities',
            queryset=Municipality.objects.only('id', 'name', 'province_id').order_by('name'),
        ))
        .order_by('name')
    )
    if context['province_filter']:
        municipalities = municipalities.filter(province__id=context['province_filter'])

    context.update({
        'municipalities': municipalities,
        'provinces': provinces,
        'selected_province': Province.objects.defer('boundary', 'boundary_simple').filter(id=context['province_filter']).first() if context['province_filter'] else None,
        'selected_municipality': Municipality.objects.defer('boundary', 'boundary_simple').filter(id=context['municipality_filter']).first() if context['municipality_filter'] else None,
    })
    return render(request, 'curator/assessments.html', context)


@login_required
@curator_required
def curator_assessments_ajax(request):
    """AJAX: Render only the filtered assessments results (chips, info bar, table, pagination)."""
    context = _curator_assessments_filter_context(request)
    return render(request, 'curator/assessments/_results.html', context)


@login_required
@curator_required
def curator_assessment_detail(request, assessment_id):
    """Curator: View assessment details with duplicate detection."""
    assessment = get_object_or_404(
        Assessment.objects.select_related(
            'municipality', 'barangay', 'uploaded_by', 'reviewed_by'
        ).prefetch_related('transects__species_data__species', 'images'),
        id=assessment_id,
    )
    transects = assessment.transects.prefetch_related('species_data__species').all()

    # Parse Excel files on-the-fly if no species records yet
    parsed_species = []
    has_species_records = TransectSpecies.objects.filter(transect__assessment=assessment).exists()
    if not has_species_records:
        for transect in transects:
            if transect.shallow_excel and os.path.exists(transect.shallow_excel.path):
                sp, _ = parse_cpc_excel(transect.shallow_excel.path)
                for s in sp:
                    s['depth'] = 'Shallow'
                    s['transect_id'] = transect.id
                    s['transect_number'] = transect.transect_number
                    s['display_sub_category'] = Species._sentence_case(s['sub_category'])
                    s['display_major_category'] = Species._sentence_case(s['major_category'])
                    parsed_species.append(s)
            if transect.deep_excel and os.path.exists(transect.deep_excel.path):
                sp, _ = parse_cpc_excel(transect.deep_excel.path)
                for s in sp:
                    s['depth'] = 'Deep'
                    s['transect_id'] = transect.id
                    s['transect_number'] = transect.transect_number
                    s['display_sub_category'] = Species._sentence_case(s['sub_category'])
                    s['display_major_category'] = Species._sentence_case(s['major_category'])
                    parsed_species.append(s)

    return render(request, 'curator/assessment_detail.html', {
        'assessment': assessment,
        'transects': transects,
        'parsed_species': parsed_species,
        'has_species_records': has_species_records,
        **_assessment_boundary_context(assessment),
    })


@login_required
@curator_required
def curator_confirm_approval(request, assessment_id):
    """Curator: Show approval warnings before confirming."""
    try:
        assessment = Assessment.objects.select_related(
            'municipality', 'barangay', 'uploaded_by'
        ).get(id=assessment_id)
    except Assessment.DoesNotExist:
        messages.error(request, f'Assessment does not exist anymore. It may have been deleted by another user.')
        return redirect('curator_assessments')

    if assessment.status != 'submitted':
        status_display = assessment.get_status_display()
        messages.warning(request, f'Assessment is no longer pending review. It was already {status_display} by another user.')
        return redirect('curator_assessments')

    transects = assessment.transects.all()

    all_species = []
    for transect in transects:
        if transect.shallow_excel and os.path.exists(transect.shallow_excel.path):
            species_list, _ = parse_cpc_excel(transect.shallow_excel.path)
            for sp in species_list:
                sp['transect'] = transect.transect_number
                sp['depth'] = 'Shallow'
                sp['display_sub_category'] = Species._sentence_case(sp['sub_category'])
                sp['display_major_category'] = Species._sentence_case(sp['major_category'])
                all_species.append(sp)
        if transect.deep_excel and os.path.exists(transect.deep_excel.path):
            species_list, _ = parse_cpc_excel(transect.deep_excel.path)
            for sp in species_list:
                sp['transect'] = transect.transect_number
                sp['depth'] = 'Deep'
                sp['display_sub_category'] = Species._sentence_case(sp['sub_category'])
                sp['display_major_category'] = Species._sentence_case(sp['major_category'])
                all_species.append(sp)

    duplicate_warnings, within_warnings, unique_new = get_review_warnings(all_species, assessment)

    has_warnings = bool(duplicate_warnings or within_warnings or unique_new)

    return render(request, 'curator/confirm_approval.html', {
        'assessment': assessment,
        'transects': transects,
        'all_species': all_species,
        'duplicate_warnings': duplicate_warnings,
        'within_warnings': within_warnings,
        'new_species': unique_new,
        'has_warnings': has_warnings,
        **_assessment_boundary_context(assessment),
    })


@login_required
@curator_required
def curator_assessment_action(request, assessment_id):
    """Curator: Approve, reject, or return assessment to pending."""
    from .audit import log_security_event
    with transaction.atomic():
        try:
            assessment = Assessment.objects.select_for_update().get(id=assessment_id)
        except Assessment.DoesNotExist:
            messages.error(request, f'Assessment does not exist anymore. It may have been deleted by another user.')
            return redirect('curator_assessments')

        action = request.POST.get('action')
        built_in = {val for val, label in Assessment.METHODOLOGY_CHOICES}

        if action in ('approve', 'reject') and assessment.status != 'submitted':
            status_display = assessment.get_status_display()
            messages.warning(request, f'Assessment is no longer pending review. It was already {status_display} by another user. Please refresh the page.')
            return redirect('curator_assessments')

        if action == 'return_to_pending' and assessment.status not in ('approved', 'rejected'):
            status_display = assessment.get_status_display()
            messages.warning(request, f'Assessment cannot be returned to pending. Current status: {status_display}. Please refresh the page.')
            return redirect('curator_assessments')

        if action == 'approve':
            assessment.status = 'approved'
            assessment.reviewed_by = request.user
            assessment.approved_at = timezone.now()
            assessment.save()
            species_count = populate_species_from_excel(assessment)
            save_barangay_transect_coords(assessment)
            if assessment.methodology not in built_in:
                CustomMethodology.objects.get_or_create(name=assessment.methodology)
            messages.success(request, f'Assessment approved. {species_count} sub category record(s) created.')
            log_security_event('assessment_approved', request=request, details={'assessment_id': assessment.id})
            if assessment.uploaded_by != request.user:
                create_assessment_notification(
                    assessment.uploaded_by, assessment, 'approved',
                    f'Assessment Approved',
                    f'Your assessment for {assessment.barangay.name}, {assessment.municipality.name} has been approved by {request.user.profile.get_full_name() or request.user.email}.'
                )
        elif action == 'reject':
            rejection_reason = request.POST.get('rejection_reason', '')
            assessment.status = 'rejected'
            assessment.reviewed_by = request.user
            assessment.approved_at = None
            assessment.notes = rejection_reason
            assessment.save()
            messages.info(request, f'Assessment has been rejected.')
            log_security_event('assessment_rejected', request=request, details={'assessment_id': assessment.id, 'reason': rejection_reason})
            if assessment.uploaded_by != request.user:
                create_assessment_notification(
                    assessment.uploaded_by, assessment, 'rejected',
                    f'Assessment Rejected',
                    f'Your assessment for {assessment.barangay.name}, {assessment.municipality.name} has been rejected. Reason: {rejection_reason or "No reason provided."}'
                )
        elif action == 'return_to_pending':
            assessment.status = 'submitted'
            assessment.reviewed_by = None
            assessment.approved_at = None
            assessment.notes = ''
            assessment.overall_coral_cover = None
            assessment.condition = None
            assessment.save()
            if assessment.uploaded_by != request.user:
                create_assessment_notification(
                    assessment.uploaded_by, assessment, 'returned',
                    f'Assessment Returned to Pending',
                    f'Your assessment for {assessment.barangay.name}, {assessment.municipality.name} has been returned to pending review.'
                )
            if assessment.methodology not in built_in:
                other_approved = Assessment.objects.filter(
                    status='approved', methodology=assessment.methodology
                ).exclude(id=assessment.id).exists()
                if not other_approved:
                    CustomMethodology.objects.filter(name=assessment.methodology).delete()
            cleanup_barangay_transect_coords(assessment)
            transects = assessment.transects.all()
            species_ids = list(TransectSpecies.objects.filter(
                transect__in=transects
            ).values_list('species_id', flat=True).distinct())
            deleted, _ = TransectSpecies.objects.filter(transect__in=transects).delete()
            if species_ids:
                other_approved_species = set(TransectSpecies.objects.filter(
                    transect__assessment__status='approved'
                ).exclude(transect__assessment=assessment).values_list('species_id', flat=True).distinct())
                orphan_ids = set(species_ids) - other_approved_species
                if orphan_ids:
                    Species.objects.filter(id__in=orphan_ids, source=Species.SOURCE_ASSESSMENT).delete()
            messages.success(request, f'Assessment returned to pending. {deleted} sub category record(s) removed.')
        else:
            messages.error(request, 'Invalid action.')

        notify_assessment_refresh(action)

    return redirect('curator_assessments')


# ==================== SPECIES SUGGESTIONS API ====================

@login_required
@require_GET
def get_species_suggestions(request):
    """API: Get species that have been observed in approved assessments for a barangay.
    Only returns species from approved assessments."""
    barangay_id = request.GET.get('barangay_id')
    if not barangay_id:
        return JsonResponse({'species': []})

    species = Species.objects.filter(
        transect_data__transect__assessment__barangay_id=barangay_id,
        transect_data__transect__assessment__status='approved',
    ).distinct().values('id', 'sub_category', 'major_category', 'code')

    return JsonResponse({'species': list(species)})


# ==================== USER PROFILE VIEWS ====================

@login_required
def profile_view(request):
    """
    View for users to see their own profile
    """
    return render(request, 'profile/view.html', {'user': request.user})

@login_required
def profile_upload_photo(request):
    """
    Upload a new profile photo directly (no other profile fields).
    """
    if request.method != 'POST':
        return redirect('profile_view')
    picture = request.FILES.get('profile_picture')
    if not picture:
        return JsonResponse({'ok': False, 'error': 'No photo selected.'}, status=400)
    if picture.size > 5 * 1024 * 1024:
        return JsonResponse({'ok': False, 'error': 'Photo must be under 5 MB.'}, status=400)
    if not picture.content_type.startswith('image/'):
        return JsonResponse({'ok': False, 'error': 'Please select an image file.'}, status=400)
    profile = request.user.profile
    if profile.profile_picture:
        try:
            profile.profile_picture.delete(save=False)
        except Exception:
            pass
    profile.profile_picture = picture
    profile.save()
    return JsonResponse({'ok': True, 'url': profile.profile_picture.url if profile.profile_picture else ''})

@login_required
def profile_edit(request):
    """
    View for users to edit their own profile
    """
    if request.method == 'POST':
        form = UserProfileForm(request.POST, request.FILES, instance=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, 'Your profile has been updated successfully!')
            return redirect('profile_view')
        else:
            error_list = []
            for field, errors in form.errors.items():
                label = form[field].label if field in form.fields else field.replace('_', ' ').title()
                for err in errors:
                    error_list.append(f"{label}: {err}")
            messages.error(request, '\n'.join(error_list) if error_list else 'Please correct the errors below.')
    else:
        form = UserProfileForm(instance=request.user)
    
    return render(request, 'profile/edit.html', {'form': form})

@login_required
def profile_change_password(request):
    """
    View for users to change their password
    """
    if request.method == 'POST':
        form = CustomPasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            from .audit import log_security_event
            log_security_event('password_change', request=request)
            messages.success(request, '✅ Your password has been changed successfully!')
            return redirect('profile_view')
        else:
            error_list = []
            for field, errors in form.errors.items():
                label = form[field].label if field in form.fields else field.replace('_', ' ').title()
                for err in errors:
                    error_list.append(f"{label}: {err}")
            messages.error(request, '\n'.join(error_list) if error_list else 'Please correct the errors below.')
    else:
        form = CustomPasswordChangeForm(request.user)
    
    return render(request, 'profile/change_password.html', {'form': form})


# ==================== PUBLIC MAP DASHBOARD ====================

def public_dashboard(request):
    """Public interactive map dashboard page (no login required)."""
    response = render(request, 'public/dashboard.html', {'active_page': 'explore'})
    response['Cache-Control'] = 'no-store'
    return response


@require_GET
def public_location_options(request):
    """Public API: Return filter options (all provinces, and cascading municipalities/barangays)."""
    province_id = request.GET.get('province_id')
    municipality_id = request.GET.get('municipality_id')
    light = request.GET.get('light') == '1'

    latest = Assessment.objects.filter(status='approved').order_by('-assessment_date', '-approved_at').first()
    latest_province_id = None
    if latest:
        latest_province_id = latest.municipality.province_id

    if light:
        # Lightweight payload for initial dropdown population and change polling:
        # names/ids only, no boundaries (keeps first paint small).
        json_response = JsonResponse({
            'provinces': [
                {'id': p['id'], 'name': p['name']}
                for p in Province.objects.order_by('name').values('id', 'name')
            ],
            'municipalities': [
                {'id': m['id'], 'name': m['name'], 'province_id': m['province_id']}
                for m in Municipality.objects.order_by('name').values('id', 'name', 'province_id')
            ],
            'barangays': [],
            'province_barangays': [],
            'latest_province_id': latest_province_id,
        })
        json_response['Cache-Control'] = 'no-store'
        return json_response

    response = {
        'provinces': [
            {
                'id': p['id'],
                'name': p['name'],
                'latitude': float(p['latitude']) if p['latitude'] is not None else None,
                'longitude': float(p['longitude']) if p['longitude'] is not None else None,
                'boundary': p.get('boundary_simple'),
            }
            for p in Province.objects.order_by('name').values('id', 'name', 'latitude', 'longitude', 'boundary_simple')
        ],
        'latest_province_id': latest_province_id,
    }

    if municipality_id:
        response['barangays'] = [
            {
                'id': b['id'],
                'name': b['name'],
                'municipality_id': b['municipality_id'],
                'latitude': float(b['latitude']) if b['latitude'] is not None else None,
                'longitude': float(b['longitude']) if b['longitude'] is not None else None,
                'boundary': b.get('boundary_simple'),
            }
            for b in Barangay.objects.filter(municipality_id=municipality_id).order_by('name').values('id', 'name', 'municipality_id', 'latitude', 'longitude', 'boundary_simple')
        ]
    else:
        response['barangays'] = []

    if province_id:
        response['municipalities'] = [
            {
                'id': m['id'],
                'name': m['name'],
                'province_id': m['province_id'],
                'latitude': float(m['latitude']) if m['latitude'] is not None else None,
                'longitude': float(m['longitude']) if m['longitude'] is not None else None,
                'boundary': m.get('boundary_simple'),
            }
            for m in Municipality.objects.filter(province_id=province_id).order_by('name').values('id', 'name', 'province_id', 'latitude', 'longitude', 'boundary_simple')
        ]
        response['province_barangays'] = [
            {
                'id': b['id'],
                'name': b['name'],
                'municipality_id': b['municipality_id'],
                'latitude': float(b['latitude']) if b['latitude'] is not None else None,
                'longitude': float(b['longitude']) if b['longitude'] is not None else None,
                'boundary': b.get('boundary_simple'),
            }
            for b in Barangay.objects.filter(municipality__province_id=province_id).order_by('name').values('id', 'name', 'municipality_id', 'latitude', 'longitude', 'boundary_simple')
        ]
    else:
        response['municipalities'] = [
            {
                'id': m['id'],
                'name': m['name'],
                'province_id': m['province_id'],
                'latitude': float(m['latitude']) if m['latitude'] is not None else None,
                'longitude': float(m['longitude']) if m['longitude'] is not None else None,
                'boundary': m.get('boundary_simple'),
            }
            for m in Municipality.objects.order_by('name').values('id', 'name', 'province_id', 'latitude', 'longitude', 'boundary_simple')
        ]
        response['province_barangays'] = []

    json_response = JsonResponse(response)
    json_response['Cache-Control'] = 'no-store'
    return json_response


@require_GET
def public_dashboard_data(request):
    """Public API: Return all approved assessment data for the map dashboard."""
    municipality_id = request.GET.get('municipality_id')
    barangay_id = request.GET.get('barangay_id')
    province_id = request.GET.get('province_id')
    year_from = request.GET.get('year_from')
    year_to = request.GET.get('year_to')
    condition = request.GET.get('condition')

    assessments = Assessment.objects.filter(
        status='approved'
    ).select_related(
        'municipality__province', 'barangay', 'uploaded_by'
    ).prefetch_related(
        'transects__species_data__species'
    )

    if province_id:
        assessments = assessments.filter(municipality__province_id=province_id)
    if municipality_id:
        assessments = assessments.filter(municipality_id=municipality_id)
    if barangay_id:
        assessments = assessments.filter(barangay_id=barangay_id)
    if year_from:
        assessments = assessments.filter(assessment_date__year__gte=year_from)
    if year_to:
        assessments = assessments.filter(assessment_date__year__lte=year_to)
    if condition:
        assessments = assessments.filter(condition=condition)

    assessments = assessments.order_by('-assessment_date', '-approved_at')

    municipalities = {}
    total_transects = 0
    species_set = set()
    excellent = good = fair = poor = 0
    cover_sum = 0.0
    cover_count = 0
    trend_years = {}
    m_ids = set()
    b_ids = set()

    def _health_for_species(species_list):
        if not species_list:
            return {'label': None, 'avg': None}
        avg = sum(float(s.cover) for s in species_list)
        if avg >= 50: lbl = 'excellent'
        elif avg >= 25: lbl = 'good'
        elif avg >= 10: lbl = 'fair'
        else: lbl = 'poor'
        return {'label': lbl, 'avg': round(avg, 1)}

    for a in assessments:
        m_id = a.municipality_id
        m_name = a.municipality.name
        b_id = a.barangay_id
        b_name = a.barangay.name
        m_ids.add(m_id)
        b_ids.add(b_id)

        if m_id not in municipalities:
            municipalities[m_id] = {
                'id': m_id, 'name': m_name, 'province': a.municipality.province.name,
                'province_id': a.municipality.province_id, 'barangays': {}
            }
        if b_id not in municipalities[m_id]['barangays']:
            municipalities[m_id]['barangays'][b_id] = {
                'id': b_id, 'name': b_name, 'assessments': []
            }

        uploader_name = ''
        if a.uploaded_by:
            profile = getattr(a.uploaded_by, 'profile', None)
            if profile:
                uploader_name = profile.get_full_name()
            if not uploader_name:
                uploader_name = a.uploaded_by.email

        transects_list = []
        for t in a.transects.all():
            total_transects += 1
            sp = t.species_data.all()
            for ts in sp:
                species_set.add(ts.species.id)
            shallow_sp = [ts for ts in sp if ts.depth == 'shallow']
            deep_sp = [ts for ts in sp if ts.depth == 'deep']
            transects_list.append({
                'n': t.transect_number,
                's': {
                    's': [float(t.shallow_start_lat), float(t.shallow_start_lng)] if t.shallow_start_lat and t.shallow_start_lng else None,
                    'e': [float(t.shallow_end_lat), float(t.shallow_end_lng)] if t.shallow_end_lat and t.shallow_end_lng else None,
                },
                'd': {
                    's': [float(t.deep_start_lat), float(t.deep_start_lng)] if t.deep_start_lat and t.deep_start_lng else None,
                    'e': [float(t.deep_end_lat), float(t.deep_end_lng)] if t.deep_end_lat and t.deep_end_lng else None,
                },
                'sc': len(sp),
                'sh': _health_for_species(shallow_sp),
                'dh': _health_for_species(deep_sp),
                'sl': t.shallow_length,
                'dl': t.deep_length,
                'sd': float(t.shallow_depth) if t.shallow_depth is not None else None,
                'dd': float(t.deep_depth) if t.deep_depth is not None else None,
            })

        cover = float(a.overall_coral_cover) if a.overall_coral_cover is not None else None

        municipalities[m_id]['barangays'][b_id]['assessments'].append({
            'id': a.id,
            'd': str(a.assessment_date),
            'c': a.condition or '',
            'cc': cover,
            'mt': a.get_methodology_display_name(),
            'up': uploader_name,
            'tr': transects_list,
        })

        if a.condition == 'excellent':
            excellent += 1
        elif a.condition == 'good':
            good += 1
        elif a.condition == 'fair':
            fair += 1
        elif a.condition == 'poor':
            poor += 1

        if cover is not None:
            cover_sum += cover
            cover_count += 1

        year = a.assessment_date.year
        if year not in trend_years:
            trend_years[year] = {'sum': 0.0, 'count': 0}
        if cover is not None:
            trend_years[year]['sum'] += cover
            trend_years[year]['count'] += 1

    munis_geo = {
        mg.id: mg for mg in Municipality.objects.filter(id__in=m_ids).defer('boundary')
    }
    brgs_geo = {
        bg.id: bg for bg in Barangay.objects.filter(id__in=b_ids).defer('boundary')
    }

    result_m = []
    for m_id, m_data in municipalities.items():
        mgeo = munis_geo.get(m_id)
        b_list = []
        for b_id, b_data in m_data['barangays'].items():
            b_as = b_data['assessments']
            bgeo = brgs_geo.get(b_id)
            lcv = None
            lc = ''
            for ba in b_as:
                if ba['cc'] is not None:
                    lcv = ba['cc']
                    lc = ba['c']
                    break

            all_lngs = []
            all_lats = []
            for ba in b_as:
                for bt in ba['tr']:
                    for depth_data in [bt['s'], bt['d']]:
                        if depth_data['s']:
                            all_lats.append(depth_data['s'][0])
                            all_lngs.append(depth_data['s'][1])
                        if depth_data['e']:
                            all_lats.append(depth_data['e'][0])
                            all_lngs.append(depth_data['e'][1])

            b_lat = None
            b_lng = None
            if bgeo and bgeo.latitude is not None and bgeo.longitude is not None:
                b_lat = float(bgeo.latitude)
                b_lng = float(bgeo.longitude)
            elif all_lats:
                b_lat = round(sum(all_lats) / len(all_lats), 6)
                b_lng = round(sum(all_lngs) / len(all_lngs), 6)

            b_list.append({
                'id': b_id,
                'name': b_data['name'],
                'lat': b_lat,
                'lng': b_lng,
                'boundary': (bgeo.boundary_simple or bgeo.boundary) if bgeo else None,
                'lcv': lcv,
                'lc': lc,
                'ac': len(b_as),
                'a': b_as,
            })

        m_lat = None
        m_lng = None
        if mgeo and mgeo.latitude is not None and mgeo.longitude is not None:
            m_lat = float(mgeo.latitude)
            m_lng = float(mgeo.longitude)
        else:
            m_lngs = [b['lng'] for b in b_list if b['lng']]
            m_lats = [b['lat'] for b in b_list if b['lat']]
            if m_lats:
                m_lat = round(sum(m_lats) / len(m_lats), 6)
                m_lng = round(sum(m_lngs) / len(m_lngs), 6)

        result_m.append({
            'id': m_id,
            'name': m_data['name'],
            'province': m_data.get('province', ''),
            'province_id': m_data.get('province_id'),
            'lat': m_lat,
            'lng': m_lng,
            'boundary': (mgeo.boundary_simple or mgeo.boundary) if mgeo else None,
            'b': b_list,
        })

    province_by_id = {}
    provinces_by_name = {}
    for m in result_m:
        pname = m.get('province')
        pid = m.get('province_id')
        if pname and pid is not None and pname not in provinces_by_name:
            provinces_by_name[pname] = True
            province_by_id[pid] = pname
    result_provinces = [{'id': pid, 'name': pname} for pid, pname in province_by_id.items()]

    result_t = []
    for year in sorted(trend_years.keys()):
        td = trend_years[year]
        result_t.append({
            'year': year,
            'avg_cover': round(td['sum'] / td['count'], 1) if td['count'] > 0 else None,
            'count': td['count'],
        })

    json_response = JsonResponse({
        'm': result_m,
        'provinces': result_provinces,
        's': {
            'total_assessments': len(assessments),
        'total_transects': total_transects,
        'avg_cover': round(cover_sum / cover_count, 1) if cover_count > 0 else 0,
        'total_species': len(species_set),
        'excellent': excellent,
        'good': good,
        'fair': fair,
        'poor': poor,
    },
    't': result_t,
})
    json_response['Cache-Control'] = 'no-store'
    return json_response


@require_GET
def assessment_detail_api(request, assessment_id):
    """Public API: Return full species data for a single assessment (on-demand)."""
    try:
        a = Assessment.objects.select_related(
            'municipality__province', 'barangay', 'uploaded_by'
        ).prefetch_related(
            'transects__species_data__species'
        ).get(id=assessment_id, status='approved')
    except Assessment.DoesNotExist:
        return JsonResponse({'error': 'Assessment not found'}, status=404)

    uploader_name = ''
    if a.uploaded_by:
        profile = getattr(a.uploaded_by, 'profile', None)
        if profile:
            uploader_name = profile.get_full_name()
        if not uploader_name:
            uploader_name = a.uploaded_by.email

    transects = []
    for t in a.transects.all():
        sp = []
        for ts in t.species_data.all():
            sp.append({
                'co': ts.species.code,
                'nm': ts.species.sub_category,
                'fm': ts.species.major_category,
                'cv': float(ts.cover),
                'dp': ts.depth,
            })
        transects.append({
            'n': t.transect_number,
            'sp': sp,
        })

    cover = float(a.overall_coral_cover) if a.overall_coral_cover is not None else None

    return JsonResponse({
        'id': a.id,
        'd': str(a.assessment_date),
        'c': a.condition or '',
        'cc': cover,
        'mt': a.get_methodology_display_name(),
        'up': uploader_name,
        'municipality': a.municipality.name,
        'province': a.municipality.province.name,
        'barangay': a.barangay.name,
        'tr': transects,
    })


@login_required
def serve_temp_file(request, tmp_dir_name, file_path):
    """Serve a file from a temp directory for preview during upload flow.
    Only serves files belonging to the current user's pending assessment."""
    from django.http import FileResponse, Http404

    pending = request.session.get('pending_assessment')
    if not pending:
        raise Http404

    tmp_dir = pending.get('tmp_dir', '')
    if not tmp_dir:
        raise Http404

    # Security: verify the requested file is inside the user's temp dir
    real_tmp = os.path.realpath(tmp_dir)
    requested = os.path.realpath(os.path.join(tmp_dir, file_path))

    if not requested.startswith(real_tmp + os.sep) and requested != real_tmp:
        raise Http404

    if not os.path.isfile(requested):
        raise Http404

    return FileResponse(open(requested, 'rb'))


@login_required
@require_POST
def remove_temp_image(request):
    """AJAX: Remove a single image from the pending assessment session."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    pending = request.session.get('pending_assessment')
    if not pending:
        return JsonResponse({'error': 'No pending assessment'}, status=400)

    rel_path = request.POST.get('path', '')
    if not rel_path:
        return JsonResponse({'error': 'No path provided'}, status=400)

    image_tmps = pending.get('image_tmps', [])

    # Find and remove the image
    new_tmps = []
    removed = False
    for p in image_tmps:
        basename = os.path.basename(p)
        rel = os.path.relpath(p, pending['tmp_dir']) if pending.get('tmp_dir') else basename
        if rel == rel_path or basename == rel_path:
            # Delete the actual file
            if os.path.isfile(p):
                os.remove(p)
            removed = True
        else:
            new_tmps.append(p)

    pending['image_tmps'] = new_tmps
    request.session['pending_assessment'] = pending

    return JsonResponse({'ok': True, 'removed': removed, 'remaining': len(new_tmps)})


@login_required
@require_GET
def assessments_sync(request):
    """Lightweight API: Return assessment IDs, statuses, and stats for polling.
    Returns a hash that changes when data changes, so clients only
    refetch the full table when something actually moved."""
    user_role = request.user.profile.role if hasattr(request.user, 'profile') else 'contributor'

    if user_role == 'contributor':
        assessments = Assessment.objects.filter(
            uploaded_by=request.user
        ).select_related(
            'municipality', 'barangay', 'uploaded_by', 'reviewed_by'
        ).prefetch_related('transects')
    else:
        assessments = Assessment.objects.select_related(
            'municipality', 'barangay', 'uploaded_by', 'reviewed_by'
        ).prefetch_related('transects').all()

    status_filter = request.GET.get('status', '')
    search_query = request.GET.get('search', '')

    if status_filter:
        assessments = assessments.filter(status=status_filter)
    if search_query:
        assessments = assessments.filter(
            Q(barangay__name__icontains=search_query) |
            Q(municipality__name__icontains=search_query) |
            Q(uploaded_by__email__icontains=search_query)
        )

    rows = []
    for a in assessments:
        rows.append({
            'id': a.id,
            'status': a.status,
            'status_display': a.get_status_display(),
            'barangay': a.barangay.name if a.barangay else '',
            'municipality': a.municipality.name if a.municipality else '',
            'date': a.assessment_date.strftime('%b %d, %Y') if a.assessment_date else '',
            'uploaded_by': a.uploaded_by.profile.get_full_name() if hasattr(a.uploaded_by, 'profile') and a.uploaded_by.profile.get_full_name() else (a.uploaded_by.email if a.uploaded_by else ''),
            'reviewed_by': (a.reviewed_by.profile.get_full_name() if hasattr(a.reviewed_by, 'profile') and a.reviewed_by.profile.get_full_name() else a.reviewed_by.email) if a.reviewed_by else None,
            'transect_count': a.transects.count(),
            'coral_cover': float(a.overall_coral_cover) if a.overall_coral_cover else None,
        })

    stats = {
        'total': Assessment.objects.count(),
        'submitted': Assessment.objects.filter(status='submitted').count(),
        'approved': Assessment.objects.filter(status='approved').count(),
        'rejected': Assessment.objects.filter(status='rejected').count(),
    }

    import hashlib
    hash_input = json.dumps(rows, sort_keys=True, default=str)
    data_hash = hashlib.md5(hash_input.encode()).hexdigest()

    return JsonResponse({
        'hash': data_hash,
        'assessments': rows,
        'stats': stats,
        'role': user_role,
    })


# ==================== NOTIFICATIONS ====================

@login_required
def notifications_list(request):
    """Display all notifications for the current user."""
    from .models import Notification
    notifications = Notification.objects.filter(user=request.user)
    unread_count = notifications.filter(is_read=False).count()

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'mark_read':
            notif_id = request.POST.get('notification_id')
            if notif_id:
                Notification.objects.filter(id=notif_id, user=request.user).update(is_read=True)
        elif action == 'mark_all_read':
            Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
        return redirect('notifications_list')

    user_role = request.user.profile.role if hasattr(request.user, 'profile') else 'contributor'
    if user_role == 'admin':
        template = 'notifications/list_admin.html'
    elif user_role == 'curator':
        template = 'notifications/list_curator.html'
    else:
        template = 'notifications/list.html'

    return render(request, template, {
        'notifications': notifications,
        'unread_count': unread_count,
        'active_page': 'notifications',
    })


@login_required
@require_GET
def notifications_unread_count(request):
    """API endpoint to get unread notification count."""
    from .models import Notification
    count = Notification.objects.filter(user=request.user, is_read=False).count()
    return JsonResponse({'count': count})


@login_required
@require_GET
def notifications_recent(request):
    """API endpoint to get recent notifications for dropdown."""
    from .models import Notification
    notifs = Notification.objects.filter(user=request.user).select_related('assessment')[:15]
    unread_count = Notification.objects.filter(user=request.user, is_read=False).count()
    rows = []
    for n in notifs:
        rows.append({
            'id': n.id,
            'title': n.title,
            'message': n.message,
            'type': n.notification_type,
            'is_read': n.is_read,
            'assessment_id': n.assessment_id,
            'created_at': n.created_at.strftime('%b %d, %Y %I:%M %p'),
            'time_since': n.created_at.strftime('%b %d, %Y %I:%M %p'),
        })
    return JsonResponse({'notifications': rows, 'unread_count': unread_count})


@login_required
@require_POST
def notifications_mark_read(request):
    """API: Mark a single notification as read."""
    from .models import Notification
    body = json.loads(request.body) if request.body else {}
    notif_id = body.get('id') or request.POST.get('notification_id')
    if notif_id:
        Notification.objects.filter(id=notif_id, user=request.user).update(is_read=True)
    return JsonResponse({'ok': True})


@login_required
@require_POST
def notifications_mark_all_read(request):
    """Mark all notifications as read."""
    from .models import Notification
    Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
    return JsonResponse({'ok': True})