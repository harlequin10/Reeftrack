import os
import json
import tempfile
import shutil
import copy
import uuid
from decimal import Decimal, InvalidOperation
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
from django.core.files.uploadedfile import SimpleUploadedFile
from .geoutils import centroid_of, parse_geometry_file, parse_manual_polygon, parse_decimal as _parse_decimal, apply_boundary_simple
from .cpce import (parse_cpce_workbook, coral_species, CODE_FAMILY, list_sheets,
                   hcc_category, diversity_category, tau_count)
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync
from django.utils import timezone
from django.http import JsonResponse, HttpResponse, FileResponse
from .forms import RegisterForm, LoginForm, AdminCreateUserForm, UserProfileForm, CustomPasswordChangeForm, GoogleProfileForm, _resolve_other, _SPECIFY_CHOICES
from .decorators import admin_required, curator_required, contributor_required
from .models import (
    UserProfile, Province, Municipality, Barangay, Assessment,
    Transect, Species, SpeciesAlias, TransectSpecies, AssessmentImage, Contributor,
    CustomMethodology, MethodologyAuthor, BarangayTransect, TransectCPCEFile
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
            if transect.excel and os.path.exists(transect.excel.path):
                parsed = parse_cpce_workbook(transect.excel.path, transect.transect_number,
                                              sheet_name=transect.sheet_name)
                for s in coral_species(parsed or {}):
                    s['depth'] = transect.get_depth_display()
                    s['transect_id'] = transect.id
                    s['transect_number'] = transect.transect_number
                    s['display_sub_category'] = Species._sentence_case(s['name'])
                    s['display_major_category'] = Species._sentence_case(
                        CODE_FAMILY.get(s['code'], 'OTHER CORALS WITH NO SPECIFIC GENUS'))
                    s['cover'] = s['percent']
                    parsed_species.append(s)

    _ensure_transect_summaries(transects)
    transects = list(transects)
    total_length = round(sum(
        float(t.length) for t in transects if t.length is not None), 2)

    return render(request, 'public/assessment_detail.html', {
        'assessment': assessment,
        'transects': transects,
        'parsed_species': parsed_species,
        'has_species_records': has_species_records,
        'overall_summary': _overall_cpce_summary(transects),
        'total_length': total_length,
        **_assessment_detail_display(assessment, transects, has_species_records),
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

    from .audit import log_security_event

    if request.method == 'POST':
        form = LoginForm(request.POST)
        if form.is_valid():
            email = form.cleaned_data.get('email')
            password = form.cleaned_data.get('password')

            user = authenticate(email=email, password=password)

            if user is not None:
                if not user.is_active:
                    log_security_event('login_failed', request=request, details={'email': email, 'reason': 'deactivated'})
                    messages.error(request, 'Invalid email or password.')
                    return render(request, 'public/login.html', {'form': form})

                if hasattr(user, 'profile'):
                    if user.profile.status == 'approved':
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

def _dashboard_assessment_summary(province_id=None, municipality_id=None, base_qs=None, barangay_id=None):
    """Assessment stats (optionally scoped to a province/municipality/barangay)
    plus the recent approved/pending lists used by the admin dashboard."""
    from django.utils import timezone
    from datetime import timedelta

    qs = base_qs if base_qs is not None else Assessment.objects.all()
    if barangay_id:
        qs = qs.filter(barangay_id=barangay_id)
    elif municipality_id:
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


def _stats_barangay_id(request):
    """Optional barangay scope for dashboard status numbers (map click)."""
    barangay_id = request.GET.get('barangay_id') or None
    if barangay_id and not str(barangay_id).isdigit():
        barangay_id = None
    return barangay_id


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


def _coverage_transect_health(cover_sum, species_ids):
    if not species_ids:
        return {
            'label': None,
            'avg': None,
            'category': None,
            'category_key': '',
            'color': '#6b7280',
        }
    health = hcc_category(cover_sum)
    key = health.get('key') or ''
    return {
        'label': {'A': 'excellent', 'B': 'good', 'C': 'fair', 'D': 'poor'}.get(key),
        'avg': round(cover_sum, 1),
        'category': health.get('label'),
        'category_key': key,
        'color': health.get('color'),
    }


def _approved_transect_map(base_qs, barangay_ids):
    """Transects of each barangay's most recent approved assessment.

    The payload mirrors the Explore dashboard's transect shape so the coverage
    maps can draw the same health-coloured lines, start/end markers and popups.
    """
    if not barangay_ids:
        return {}

    rows = (base_qs.filter(barangay_id__in=barangay_ids, status='approved')
            .order_by('barangay_id', '-assessment_date', '-approved_at', '-created_at')
            .values_list('id', 'barangay_id', 'assessment_date',
                         'condition', 'overall_coral_cover'))
    latest = {}
    dates = {}
    conditions = {}
    covers = {}
    for aid, bid, date, condition, cover in rows:
        dates[aid] = date
        conditions[aid] = condition
        covers[aid] = cover
        latest.setdefault(bid, aid)
    if not latest:
        return {}

    transect_rows = list(
        Transect.objects.filter(assessment_id__in=set(latest.values()))
        .order_by('assessment_id', 'transect_number')
        .values('id', 'assessment_id', 'transect_number', 'depth',
                'start_lat', 'start_lng', 'end_lat', 'end_lng',
                'length', 'depth_m', 'sheet_name')
    )
    species_stats = {}
    if transect_rows:
        for row in (TransectSpecies.objects
                    .filter(transect_id__in=[t['id'] for t in transect_rows])
                    .values('transect_id', 'species_id', 'cover')):
            stat = species_stats.setdefault(row['transect_id'], {
                'cover': 0.0, 'species': set()
            })
            stat['cover'] += float(row['cover'] or 0)
            stat['species'].add(row['species_id'])

    lines = {}
    for t in transect_rows:
        item = {'n': t['transect_number'], 'depth': t['depth']}
        s = (t['start_lat'], t['start_lng'], t['end_lat'], t['end_lng'])
        if all(v is not None for v in s):
            item['s'] = {
                's': [float(s[0]), float(s[1])],
                'e': [float(s[2]), float(s[3])],
            }
        stat = species_stats.get(t['id'], {'cover': 0.0, 'species': set()})
        item['sh'] = _coverage_transect_health(stat['cover'], stat['species'])
        item['sc'] = len(stat['species'])
        item['sl'] = float(t['length']) if t['length'] is not None else None
        item['sd'] = float(t['depth_m']) if t['depth_m'] is not None else None
        item['sheet'] = t['sheet_name'] or ''
        if 's' in item:
            lines.setdefault(t['assessment_id'], []).append(item)

    out = {}
    for bid, aid in latest.items():
        if aid in lines:
            cover = covers[aid]
            out[bid] = {
                'assessment_id': aid,
                'date': str(dates[aid]) if dates[aid] else '',
                'condition': conditions[aid] or '',
                'cover': float(cover) if cover is not None else None,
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


def _dashboard_stats_payload(base_qs, province_id=None, municipality_id=None, barangay_id=None):
    """Numeric status summary (optionally scoped) for dashboard maps."""
    summary = _dashboard_assessment_summary(
        province_id, municipality_id, base_qs=base_qs, barangay_id=barangay_id)
    label = None
    if barangay_id:
        b = Barangay.objects.filter(id=barangay_id).only('name').first()
        label = b.name if b else None
    elif municipality_id:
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
    barangay_id = _stats_barangay_id(request)
    return JsonResponse(_dashboard_stats_payload(
        Assessment.objects.all(), province_id, municipality_id, barangay_id))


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
    barangay_id = _stats_barangay_id(request)
    summary = _dashboard_assessment_summary(province_id, municipality_id, barangay_id=barangay_id)

    label = None
    if barangay_id:
        b = Barangay.objects.filter(id=barangay_id).first()
        label = b.name if b else None
    elif municipality_id:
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
        trainer = request.POST.get('trainer', '').strip()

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

        # Trainer applies only to contributors; clear it for admin/curator.
        user.profile.trainer = trainer if user.profile.role == 'contributor' else ''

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
        trainer = request.POST.get('trainer', '').strip()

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
        user.profile.trainer = trainer  # curator only edits contributors
        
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
    Expected format: Tau | Family | Cover
    (the older "Sub Category" header is still accepted for compatibility).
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

    # Validate required columns exist. "Tau" is the current name; accept the
    # legacy "Sub Category" header so existing workbooks keep uploading.
    sub_header = next((h for h in ('tau', 'sub category', 'subcategory') if h in headers), None)
    if sub_header is None:
        wb.close()
        return [], [f'Missing required column: tau in sheet "{target_sheet}". Your file must have columns: Tau, Family, Cover']

    major_header = next((h for h in ('family', 'major category') if h in headers), None)
    if major_header is None:
        wb.close()
        return [], [f'Missing required column: family in sheet "{target_sheet}". Your file must have columns: Tau, Family, Cover']

    # Find column indices
    try:
        sub_idx = headers.index(sub_header)
        major_idx = headers.index(major_header)
    except ValueError:
        wb.close()
        return [], ['Could not find Tau and Family columns.']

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
        if sub_cat.lower() in ('tau', 'sub category', 'subcategory', '') or major_cat.lower() in ('major category', 'family', ''):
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
            errors.append('No valid tau data found. File must have rows with Tau, Family, and a positive numeric Cover value.')
        return [], errors

    return species_list, errors


def save_barangay_transect_coords(assessment):
    """Save transect coordinates from an approved assessment to BarangayTransect records."""
    transects = assessment.transects.all()
    for t in transects:
        # Check if identical coordinates already exist for this barangay.
        existing = BarangayTransect.objects.filter(
            barangay=assessment.barangay,
            depth=t.depth,
            start_lat=t.start_lat,
            start_lng=t.start_lng,
            end_lat=t.end_lat,
            end_lng=t.end_lng,
        ).first()
        if existing:
            # Update source/assessment reference if needed
            if existing.source != 'manual':
                existing.assessment = assessment
                existing.save()
        else:
            BarangayTransect.objects.create(
                barangay=assessment.barangay,
                depth=t.depth,
                start_lat=t.start_lat,
                start_lng=t.start_lng,
                end_lat=t.end_lat,
                end_lng=t.end_lng,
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
            depth=rec.depth,
            start_lat=rec.start_lat,
            start_lng=rec.start_lng,
            end_lat=rec.end_lat,
            end_lng=rec.end_lng,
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
        depth=btc.depth,
        start_lat=btc.start_lat,
        start_lng=btc.start_lng,
        end_lat=btc.end_lat,
        end_lng=btc.end_lng,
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

    Coral cover = SUM of the per-species cover percentages for each transect
    (species are mutually-exclusive shares of the sampled points), then the
    average of the per-transect covers so each transect weighs equally.
    """
    transect_covers = []
    for transect in assessment.transects.all():
        covers = TransectSpecies.objects.filter(transect=transect).values_list('cover', flat=True)
        if covers:
            transect_covers.append(sum(Decimal(str(c)) for c in covers))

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
    Import CPCe Excel data for all transects in an assessment, then compute the
    overall coral cover. Called when an assessment is approved.

    Each transect has one CPCe Excel file; its "RESULTS SUMMARY CHART" provides
    the major-category breakdown (stored on transect.summary) and the hard-coral
    species list (stored as TransectSpecies with the transect's depth).
    """
    from .cpce import parse_cpce_workbook, coral_species, CODE_FAMILY

    created_count = 0
    for transect in assessment.transects.all():
        if not transect.excel or not os.path.exists(transect.excel.path):
            continue

        parsed = parse_cpce_workbook(transect.excel.path, transect.transect_number,
                                              sheet_name=transect.sheet_name)
        if not parsed:
            continue

        # Store the major-category summary on the transect.
        transect.summary = {
            'major': parsed['major'],
            'total_points': parsed['total_points'],
        }
        transect.save(update_fields=['summary'])

        # Store hard-coral species.
        for sp in coral_species(parsed):
            family = CODE_FAMILY.get(sp['code'], 'OTHER CORALS WITH NO SPECIFIC GENUS')
            species, _ = get_or_create_species(
                sp['name'], family,
                source=Species.SOURCE_ASSESSMENT, assessment=assessment,
            )
            TransectSpecies.objects.create(
                transect=transect, species=species, depth=transect.depth,
                cover=round(float(sp['percent']), 4),
            )
            created_count += 1

    compute_overall_coral_cover(assessment)

    return created_count


def _canonical_transect_coordinate_key(record):
    """Return an order-insensitive key for a complete transect start/end line."""
    try:
        values = [
            record.get('start_lat'), record.get('start_lng'),
            record.get('end_lat'), record.get('end_lng'),
        ]
        if any(v is None or str(v).strip() == '' for v in values):
            return None
        numbers = [Decimal(str(v).strip()) for v in values]
        if not all(n.is_finite() for n in numbers):
            return None
    except (ValueError, TypeError, InvalidOperation, AttributeError):
        return None

    start = (numbers[0], numbers[1])
    end = (numbers[2], numbers[3])
    return min((start, end), (end, start))


def _transect_uniqueness_key(assessment, transect):
    """Stable key for counting reused/unique transects once per barangay."""
    canonical = _canonical_transect_coordinate_key({
        'start_lat': transect.start_lat,
        'start_lng': transect.start_lng,
        'end_lat': transect.end_lat,
        'end_lng': transect.end_lng,
    })
    barangay_id = assessment.barangay_id
    depth = transect.depth or ''
    if canonical is not None:
        return ('coords', barangay_id, canonical, depth)
    # No complete coordinates: fall back to barangay + transect number.
    return ('number', barangay_id, transect.transect_number, depth)


def _find_duplicate_transect_coordinate(candidate, records, exclude_idx=None):
    """Return the index of another active transect sharing candidate coordinates."""
    key = _canonical_transect_coordinate_key(candidate)
    if key is None:
        return None

    for idx, record in enumerate(records):
        if idx == exclude_idx or record.get('remove'):
            continue
        if _canonical_transect_coordinate_key(record) == key:
            return idx
    return None


def _transect_coordinate_duplicate_message(transect_number, match_number):
    return (
        f'Transect {transect_number} cannot use the same transect coordinates as '
        f'Transect {match_number}. Please use different start/end coordinates for each transect.'
    )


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
        existing_species = t.get('species', [])
        if not existing_species:
            continue
        other_set = {(sp['sub_category'].lower(), sp['major_category'].lower(), round(sp['cover'], 2)) for sp in existing_species}
        overlap = species_set & other_set
        if len(overlap) == len(species_set) and len(species_set) == len(other_set) and len(species_set) > 0:
            warnings.append(
                f'Duplicate detected: This {depth} transect has the exact same {len(species_set)} tau with identical cover values as Transect {t["transect_number"]}.'
            )
        elif len(overlap) > 0:
            warnings.append(
                f'{len(overlap)} of {len(species_set)} tau match exactly with Transect {t["transect_number"]} (same tau + cover).'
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
                    f'EXACT DUPLICATE: This {depth} file matches 100% ({len(species_set)} tau) with a previous assessment '
                    f'({location}, {assessment.assessment_date}).'
                )
            else:
                warnings.append(
                    f'EXACT DUPLICATE: This {depth} file matches 100% ({len(species_set)} tau) with a previous assessment '
                    f'at different location ({location}, {assessment.assessment_date}).'
                )
        elif match_pct > 75:
            warnings.append(
                f'High similarity ({match_pct:.0f}%) with a previous assessment '
                f'({location}, {assessment.assessment_date}): {len(overlap)}/{total} tau match exactly.'
            )
        elif match_pct > 50:
            warnings.append(
                f'{match_pct:.0f}% similarity with a previous assessment '
                f'({location}, {assessment.assessment_date}): {len(overlap)}/{total} tau match.'
            )

    return warnings


def _excel_species_for_transects(transects):
    """Parse hard-coral rows from transect CPCe workbooks (no DB writes)."""
    all_species = []
    for transect in transects:
        if transect.excel and os.path.exists(transect.excel.path):
            parsed = parse_cpce_workbook(transect.excel.path, transect.transect_number,
                                          sheet_name=transect.sheet_name)
            for sp in coral_species(parsed or {}):
                family = CODE_FAMILY.get(sp['code'], 'OTHER CORALS WITH NO SPECIFIC GENUS')
                sp['transect'] = transect.transect_number
                sp['depth'] = transect.get_depth_display()
                sp['sub_category'] = sp['name']
                sp['major_category'] = family
                sp['cover'] = round(float(sp['percent']), 2)
                sp['display_sub_category'] = Species._sentence_case(sp['name'])
                sp['display_major_category'] = Species._sentence_case(family)
                all_species.append(sp)
    return all_species


def _assessment_detail_display(assessment, transects, has_species_records):
    """Return assessment + per-transect display grades for saved or pending data.

    Approved assessments read saved ``TransectSpecies``. Submitted / pending
    assessments render grades on the fly from uploaded CPCe workbooks without
    mutating the assessment or creating ``TransectSpecies`` rows.
    """
    transects = list(transects)

    if has_species_records:
        diversity = assessment.diversity
        coral_cover = assessment.overall_coral_cover
        condition_key = assessment.condition or ''
        condition_display = assessment.get_condition_display() if assessment.condition else None
        for t in transects:
            t.display_health = t.health
            t.display_diversity = t.diversity
    else:
        all_species = _excel_species_for_transects(transects)
        grade = _review_grade_context(transects, all_species)
        overall_cover = grade.get('overall_cover')
        overall_health = grade.get('overall_health')
        overall_diversity = grade.get('overall_diversity') or {}
        coral_cover = assessment.overall_coral_cover if assessment.overall_coral_cover is not None else overall_cover
        condition_key = assessment.condition or {
            'A': 'excellent', 'B': 'good', 'C': 'fair', 'D': 'poor',
        }.get((overall_health or {}).get('key'), '')
        condition_display = (
            assessment.get_condition_display() if assessment.condition
            else ((overall_health or {}).get('label'))
        )
        diversity = overall_diversity
        for t in transects:
            t.display_health = t.review_health
            t.display_diversity = t.review_diversity

    # Shared assessment views render only `.cpc` entries with a matching
    # original image. Keep all `.cpc` attached, but don't show no-image or
    # unreferenced extras. Original images without `.cpc` aren't rendered.
    for t in transects:
        try:
            cpce_files = list(t.cpce_files.all())
        except Exception:
            cpce_files = []
        t.viewable_cpce_files = [f for f in cpce_files if f.image]

    return {
        'detail_coral_cover': coral_cover,
        'detail_condition_key': condition_key or '',
        'detail_condition_display': condition_display,
        'detail_diversity': diversity or {},
    }


def _review_grade_context(transects, all_species):
    """Score review pages with Licuanan et al. (2020) grades.

    Submitted assessments have no saved ``TransectSpecies`` rows yet, so the
    model properties would report "Not rated". Mirror the contributor preview
    and score the hard-coral rows parsed on the fly instead.
    """
    by_transect = {}
    for sp in all_species:
        by_transect.setdefault(sp['transect'], []).append(sp)

    for t in transects:
        rows = by_transect.get(t.transect_number, [])
        cover = sum(float(sp.get('percent') or sp.get('cover') or 0) for sp in rows)
        t.review_cover = round(cover, 2)
        t.review_health = hcc_category(cover)
        t.review_taus = tau_count(rows)
        t.review_diversity = diversity_category(t.review_taus)

    transect_list = list(transects)
    overall_cover = (round(sum(t.review_cover for t in transect_list) / len(transect_list), 2)
                     if transect_list else None)
    overall_health = hcc_category(overall_cover) if overall_cover is not None else None
    overall_taus = tau_count(all_species)
    overall_diversity = diversity_category(overall_taus)
    return {
        'overall_cover': overall_cover,
        'overall_health': overall_health,
        'overall_taus': overall_taus,
        'overall_diversity': overall_diversity,
    }


def _ensure_transect_summaries(transects):
    """Fill in missing CPCe summaries from each transect's workbook (in memory).

    Older submissions were saved before the summary was persisted, so detail
    pages reconstruct it on the fly for display without writing to the DB.
    """
    for t in transects:
        if t.summary:
            continue
        if t.excel and os.path.exists(t.excel.path):
            parsed = parse_cpce_workbook(t.excel.path, t.transect_number,
                                         sheet_name=t.sheet_name)
            if parsed:
                t.summary = {'major': parsed.get('major') or [],
                             'total_points': parsed.get('total_points')}


def _overall_cpce_summary(transects):
    """Combine every transect's CPCe RESULTS SUMMARY CHART into one table.

    Percentages are the mean of the per-transect percentages (the same
    average-across-transects rule used for coral cover/health), while the
    points column reports the pooled total point count for each category.
    """
    totals = {}
    total_points = 0
    transects = list(transects)
    for t in transects:
        # Works for saved Transect objects and for pending wizard dicts.
        summary = (t.get('summary') if isinstance(t, dict) else t.summary) or {}
        major = summary.get('major') or []
        t_points = summary.get('total_points')
        if not t_points:
            t_points = sum(int(m.get('points') or 0) for m in major)
        total_points += int(t_points or 0)
        for m in major:
            name = (m.get('name') or '').strip()
            if not name:
                continue
            row = totals.setdefault(name, {'name': name, 'points': 0,
                                           'percent_total': 0.0})
            row['points'] += int(m.get('points') or 0)
            row['percent_total'] += float(m.get('percent') or 0)

    major_rows = []
    for row in totals.values():
        pct = (row['percent_total'] / len(transects)) if transects else 0
        major_rows.append({'name': row['name'], 'points': row['points'],
                           'percent': round(pct, 2)})

    return {
        'major': major_rows,
        'total_points': total_points,
        'transect_count': len(transects),
    }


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
                    'message': f'Transect {tnum}: Shallow and Deep files have the exact same {len(overlap)} tau with identical cover values.',
                    'severity': 'exact',
                    'overlap_count': len(overlap),
                    'total': len(overlap),
                    'transect_number': tnum,
                    'location': f'{assessment.barangay.name}, {assessment.municipality.name}, {assessment.municipality.province.name}',
                    'date': assessment.assessment_date,
                })
            elif len(overlap) > 0:
                within_warnings.append({
                    'message': f'Transect {tnum}: {len(overlap)} of {max(len(shallow), len(deep))} tau are identical between Shallow and Deep.',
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


def _removed_temp_image_reference(img_path, removed, tmp_dir=None):
    """Match remove-temp-image references (relative, normalized, or basename)."""
    removed_raw = [str(p).strip() for p in (removed or []) if str(p).strip()]
    removed_norm = {p.replace('\\', '/').strip('/') for p in removed_raw}
    removed_names = {os.path.basename(p.replace('\\', '/')) for p in removed_raw}
    base = os.path.basename(img_path)
    if base in removed_names or img_path in removed_raw:
        return True
    rel = ''
    try:
        rel = os.path.relpath(img_path, tmp_dir or os.path.dirname(img_path)).replace(os.sep, '/')
    except (ValueError, TypeError):
        pass
    return bool(rel and (rel in removed_norm or rel.strip('/') in removed_norm))


def _assessment_draft_label(pending):
    """Short human-readable title for an in-progress assessment draft."""
    barangay = (pending or {}).get('barangay_name') or 'New assessment'
    location = ', '.join(filter(None, [
        (pending or {}).get('municipality_name') or '',
        (pending or {}).get('province_name') or '',
    ]))
    return barangay + (f', {location}' if location else '')


def _persist_assessment_draft(request, pending, saved_step='assessment'):
    """Save/update one named in-progress draft in a per-user session collection."""
    pending = copy.deepcopy(pending or {})
    pending['is_draft'] = True
    request.session['pending_assessment'] = copy.deepcopy(pending)
    pending_transect = copy.deepcopy(request.session.get('pending_transect') or {})

    drafts = copy.deepcopy(request.session.get('assessment_drafts') or [])
    active_id = request.session.get('active_assessment_draft_id')
    now = timezone.now().isoformat()
    snapshot = copy.deepcopy(pending)
    updated = False
    if active_id:
        for rec in drafts:
            if rec.get('id') == active_id:
                rec['data'] = snapshot
                rec['pending_transect'] = pending_transect
                rec['saved_step'] = saved_step
                rec['label'] = _assessment_draft_label(snapshot)
                rec['updated_at'] = now
                rec['transect_count'] = len(snapshot.get('transects') or [])
                updated = True
                break
    if not updated:
        active_id = uuid.uuid4().hex
        drafts.append({
            'id': active_id,
            'data': snapshot,
            'pending_transect': pending_transect,
            'saved_step': saved_step,
            'label': _assessment_draft_label(snapshot),
            'created_at': now,
            'updated_at': now,
            'transect_count': len(snapshot.get('transects') or []),
        })

    request.session['assessment_drafts'] = drafts
    request.session['active_assessment_draft_id'] = active_id
    request.session.modified = True
    return active_id


@login_required
@contributor_required
@require_POST
def delete_assessment_draft(request, draft_id):
    """Delete one saved in-progress session draft; never touch submitted assessments."""
    drafts = copy.deepcopy(request.session.get('assessment_drafts') or [])
    rec = next((d for d in drafts if d.get('id') == draft_id), None)
    if not rec:
        messages.error(request, 'Draft not found.')
        return redirect(_role_assessment_list_url_name(request))

    remaining = [d for d in drafts if d.get('id') != draft_id]
    old_tmp = (rec.get('data') or {}).get('tmp_dir')
    active_id = request.session.get('active_assessment_draft_id')

    request.session['assessment_drafts'] = remaining
    if active_id == draft_id:
        request.session.pop('active_assessment_draft_id', None)
        request.session.pop('pending_assessment', None)
        request.session.pop('pending_transect', None)
    request.session.modified = True

    remaining_tmp_dirs = {(d.get('data') or {}).get('tmp_dir') for d in remaining}
    if old_tmp and old_tmp not in remaining_tmp_dirs:
        shutil.rmtree(old_tmp, ignore_errors=True)

    messages.success(request, 'Draft deleted. Other saved drafts and submitted assessments were not changed.')
    return redirect(_role_assessment_list_url_name(request))


def _remove_active_assessment_draft(request):
    """Remove only the submitted/active draft; leave other saved drafts intact."""
    active_id = request.session.pop('active_assessment_draft_id', None)
    if not active_id:
        return
    drafts = request.session.get('assessment_drafts') or []
    request.session['assessment_drafts'] = [d for d in drafts if d.get('id') != active_id]
    request.session.modified = True


def _save_assessment_draft_step1(request):
    """Save Step 1 + any staged uploads into session draft; no DB assessment."""
    pending = request.session.get('pending_assessment') or {}
    tmp_dir = pending.get('tmp_dir') or tempfile.mkdtemp()
    os.makedirs(tmp_dir, exist_ok=True)

    removed = [p.strip() for p in request.POST.get('removed_images', '').split(',') if p.strip()]
    existing_images = pending.get('image_tmps') or []
    image_tmps = [p for p in existing_images if not _removed_temp_image_reference(p, removed, tmp_dir)]

    thesis_pdf = request.FILES.get('thesis_pdf')
    existing_thesis = pending.get('thesis_tmp') if pending else None
    thesis_tmp = existing_thesis
    if thesis_pdf:
        if thesis_pdf.size > 20 * 1024 * 1024:
            return pending, 'Thesis PDF must be under 20 MB.'
        if not thesis_pdf.name.lower().endswith('.pdf'):
            return pending, 'Thesis file must be a PDF.'
        header = thesis_pdf.read(5)
        thesis_pdf.seek(0)
        if not header.startswith(b'%PDF'):
            return pending, 'Uploaded thesis is not a valid PDF file.'
        thesis_tmp = os.path.join(tmp_dir, 'thesis.pdf')
        with open(thesis_tmp, 'wb') as f:
            for chunk in thesis_pdf.chunks():
                f.write(chunk)

    images = request.FILES.getlist('images')
    img_dir = os.path.join(tmp_dir, 'images')
    os.makedirs(img_dir, exist_ok=True)
    for img in images:
        if img.size > 10 * 1024 * 1024:
            return pending, f'Image "{img.name}" must be under 10 MB.'
        if not (img.content_type or '').startswith('image/'):
            return pending, f'File "{img.name}" is not a valid image.'
        ext = os.path.splitext(img.name)[1] or '.jpg'
        fd, img_path = tempfile.mkstemp(dir=img_dir, prefix='image_', suffix=ext)
        os.close(fd)
        with open(img_path, 'wb') as f:
            for chunk in img.chunks():
                f.write(chunk)
        image_tmps.append(img_path)

    municipality_id = request.POST.get('municipality', pending.get('municipality_id', ''))
    barangay_id = request.POST.get('barangay', pending.get('barangay_id', ''))
    province_id = request.POST.get('province', pending.get('province_id', ''))
    assessment_date = request.POST.get('assessment_date', pending.get('assessment_date', ''))

    municipality = None
    if municipality_id:
        try:
            municipality = Municipality.objects.filter(id=municipality_id).first()
        except (ValueError, TypeError):
            municipality = None
    barangay = None
    if barangay_id:
        try:
            barangay = Barangay.objects.filter(id=barangay_id).first()
        except (ValueError, TypeError):
            barangay = None

    methodology_raw = request.POST.get('methodology', pending.get('methodology') or 'photo_quadrat')
    methodology_other = request.POST.get('methodology_other', pending.get('methodology_other') or '')
    methodology_other = (methodology_other or '').strip()
    methodology_author_raw = request.POST.get('methodology_author', pending.get('methodology_author') or '')
    methodology_author_other = request.POST.get('methodology_author_other', pending.get('methodology_author_other') or '')
    methodology_author_other = (methodology_author_other or '').strip()

    draft = {
        **pending,
        'province_id': province_id or (municipality.province_id if municipality else pending.get('province_id', '')),
        'municipality_id': municipality_id,
        'barangay_id': barangay_id,
        'municipality_name': municipality.name if municipality else pending.get('municipality_name', ''),
        'barangay_name': barangay.name if barangay else pending.get('barangay_name', ''),
        'province_name': municipality.province.name if municipality else pending.get('province_name', ''),
        'assessment_date': assessment_date,
        'methodology': methodology_raw,
        'methodology_other': methodology_other,
        'is_custom_methodology': methodology_raw == 'other',
        'methodology_author': methodology_author_raw,
        'methodology_author_other': methodology_author_other,
        'is_custom_methodology_author': methodology_author_raw == 'other',
        'description': (request.POST.get('description', pending.get('description', '')) or '').strip(),
        'contributor_ids': [x.strip() for x in request.POST.get('contributors', ','.join(str(x) for x in pending.get('contributor_ids', []))).split(',') if x.strip()],
        'contributor_names': request.POST.get('contributor_names', pending.get('contributor_names', '')),
        'tmp_dir': tmp_dir,
        'thesis_tmp': thesis_tmp,
        'image_tmps': image_tmps,
        'transects': pending.get('transects', []),
        'is_draft': True,
    }
    return draft, None


@login_required
@contributor_required
def upload_assessment(request):
    """Step 1: Assessment info + thesis PDF + images."""
    pending = request.session.get('pending_assessment')

    if request.method != 'POST' and request.GET.get('new'):
        old_draft = request.session.pop('pending_assessment', None) or {}
        request.session.pop('pending_transect', None)
        request.session.pop('active_assessment_draft_id', None)
        pending = None
        old_tmp = old_draft.get('tmp_dir')
        saved_drafts = request.session.get('assessment_drafts') or []
        saved_tmp_dirs = {(rec.get('data') or {}).get('tmp_dir') for rec in saved_drafts}
        if old_tmp and old_tmp not in saved_tmp_dirs:
            shutil.rmtree(old_tmp, ignore_errors=True)
        request.session.modified = True

    if request.method != 'POST' and request.GET.get('draft') and not request.GET.get('new'):
        draft_id = request.GET.get('draft')
        drafts = request.session.get('assessment_drafts') or []
        rec = next((d for d in drafts if d.get('id') == draft_id), None)
        if rec:
            pending = copy.deepcopy(rec.get('data') or {})
            request.session['pending_assessment'] = pending
            request.session['pending_transect'] = copy.deepcopy(rec.get('pending_transect') or {})
            request.session['active_assessment_draft_id'] = rec.get('id')
            request.session.modified = True
            saved_step = request.GET.get('step') or rec.get('saved_step') or 'assessment'
            if saved_step == 'transects':
                return redirect('add_transect')
            if saved_step == 'preview':
                return redirect('preview_assessment')
        else:
            messages.error(request, 'Draft not found.')
            pending = None

    if request.method != 'POST':
        # Build image info list with preview URLs
        image_info = []
        if pending:
            tmp_dir_name = os.path.basename(pending.get('tmp_dir', ''))
            for img_path in pending.get('image_tmps', []):
                # Get relative path from tmp_dir
                rel_path = os.path.relpath(img_path, pending['tmp_dir']) if pending.get('tmp_dir') else os.path.basename(img_path)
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
            'methodology_authors': methodology_author_options((pending or {}).get('methodology_author')),
            'pending': pending,
            'has_thesis': bool(pending and pending.get('thesis_tmp')),
            'thesis_url': thesis_url,
            'image_info': image_info,
        })

    if request.POST.get('action') == 'save_draft':
        draft, error = _save_assessment_draft_step1(request)
        if error:
            messages.error(request, error)
        else:
            _persist_assessment_draft(request, draft, 'assessment')
            messages.success(request, 'Draft saved. You can find it in your assessment list and keep editing before submitting.')
        return redirect('upload_assessment')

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

    methodology_author, is_custom_methodology_author = _methodology_author_from_post(request.POST)

    if not all([municipality_id, barangay_id, assessment_date]):
        messages.error(request, 'Please fill in all required fields.')
        return redirect('upload_assessment')

    # Save files to temp dir, or keep existing files from session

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

    removed = [p.strip() for p in request.POST.get('removed_images', '').split(',') if p.strip()]
    tmp_dir = existing_tmp_dir or tempfile.mkdtemp()
    os.makedirs(tmp_dir, exist_ok=True)

    image_tmps = [p for p in existing_images if not _removed_temp_image_reference(p, removed, tmp_dir)]
    thesis_tmp = existing_thesis
    if thesis_pdf:
        thesis_tmp = os.path.join(tmp_dir, 'thesis.pdf')
        with open(thesis_tmp, 'wb') as f:
            for chunk in thesis_pdf.chunks():
                f.write(chunk)

    if images:
        img_dir = os.path.join(tmp_dir, 'images')
        os.makedirs(img_dir, exist_ok=True)
        for img in images:
            ext = os.path.splitext(img.name)[1] or '.jpg'
            fd, p = tempfile.mkstemp(dir=img_dir, prefix='image_', suffix=ext)
            os.close(fd)
            with open(p, 'wb') as f:
                for chunk in img.chunks():
                    f.write(chunk)
            image_tmps.append(p)

    # Validate images are present
    if not image_tmps:
        messages.error(request, 'Please upload at least one assessment photo.')
        return redirect('upload_assessment')

    municipality = get_object_or_404(Municipality, id=municipality_id)
    barangay = get_object_or_404(Barangay, id=barangay_id, municipality=municipality)

    request.session['pending_assessment'] = {
        'province_id': municipality.province_id,
        'municipality_id': municipality_id,
        'barangay_id': barangay_id,
        'municipality_name': str(municipality),
        'barangay_name': str(barangay),
        'province_name': municipality.province.name,
        'assessment_date': assessment_date,
        'methodology': methodology,
        'is_custom_methodology': is_custom_methodology,
        'methodology_author': methodology_author,
        'is_custom_methodology_author': is_custom_methodology_author,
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
@require_POST
def cpce_sheets(request):
    """API: list the worksheets of an uploaded CPCe workbook so the user can
    choose which one belongs to the transect being added."""
    f = request.FILES.get('excel')
    if not f:
        return JsonResponse({'error': 'No file uploaded.'}, status=400)
    if f.size > 5 * 1024 * 1024:
        return JsonResponse({'error': 'File must be under 5 MB.'}, status=400)
    if not f.name.lower().endswith(('.xlsx', '.xls')):
        return JsonResponse({'error': 'Not a valid Excel file.'}, status=400)

    ext = os.path.splitext(f.name)[1]
    fd, tmp_path = tempfile.mkstemp(suffix=ext)
    try:
        with os.fdopen(fd, 'wb') as tmp:
            for chunk in f.chunks():
                tmp.write(chunk)
        sheets = list_sheets(tmp_path)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

    if not sheets:
        return JsonResponse(
            {'error': 'Could not read this workbook. Upload a CPCe .xlsx export.'}, status=400)

    # Keep the workbook's own sheet order; mark which sheets have a summary.
    suggested = next((s['name'] for s in sheets if s['has_summary']), sheets[0]['name'])
    return JsonResponse({'sheets': sheets, 'suggested': suggested})


def _cpc_referenced_image_name_from_first_line(first):
    """Extract original image filename from a `.cpc` first CSV line."""
    parts = [p.strip().strip('"') for p in (first or '').strip().split(',')]
    return os.path.basename(parts[1]) if len(parts) > 1 else ''


def _cpc_referenced_image_name(cpc_path):
    """Return the original image filename referenced on line 1 of a `.cpc`."""
    try:
        with open(cpc_path, 'r', encoding='utf-8', errors='replace') as fh:
            first = fh.readline().strip()
    except OSError:
        return ''
    return _cpc_referenced_image_name_from_first_line(first)


def _parse_cpc_text(text):
    """Parse CPCe `.cpc` text into image info, points, and annotations."""
    lines = [ln.strip() for ln in text.replace('\r\n', '\n').replace('\r', '\n').split('\n') if ln.strip()]
    first = [p.strip().strip('"') for p in (lines[0].split(',') if lines else [])]
    n = 0
    if len(lines) >= 6:
        try:
            n = int(float(lines[5].strip()))
        except (ValueError, TypeError):
            n = 0
    points = []
    for i, ln in enumerate(lines[6:6 + n], 1):
        parts = ln.split(',')
        try:
            x = float(parts[0]); y = float(parts[1])
        except (ValueError, TypeError, IndexError):
            continue
        points.append({'i': i, 'x': x, 'y': y, 'label': '', 'name': '', 'notes': ''})
    annotations = []
    for ln in lines[6 + n:]:
        parts = [p.strip().strip('"') for p in ln.split(',')]
        if not parts or not parts[0]:
            continue
        annotations.append({
            'label': parts[0],
            'name': parts[1] if len(parts) > 1 else '',
            'notes': parts[2] if len(parts) > 2 else '',
            'extra': parts[3] if len(parts) > 3 else '',
        })
    label_map = {a['label']: a for a in annotations}
    for p in points:
        # CPCe labels points alphabetically (A,B,C,...); map by order fallback.
        a = label_map.get(p['label']) or label_map.get(chr(ord('A') + p['i'] - 1) if p['i'] <= 26 else '')
        if a:
            p['label'] = a['label']; p['name'] = a['name']
    def _int(v, default):
        try:
            return int(float(v))
        except (ValueError, TypeError):
            return default
    scaled_width = _int(first[2], 60000) if len(first) > 2 else 60000
    scaled_height = _int(first[3], 45000) if len(first) > 3 else 45000
    return {
        'image_path': first[1] if len(first) > 1 else '',
        'image_name': os.path.basename(first[1]) if len(first) > 1 else '',
        'scaled_width': scaled_width or 60000,
        'scaled_height': scaled_height or 45000,
        'image_width': _int(first[4], 0) if len(first) > 4 else 0,
        'image_height': _int(first[5], 0) if len(first) > 5 else 0,
        'point_count': len(points),
        'points': points,
        'annotations': annotations,
        'raw': text,
    }


def _cpc_match_key(name):
    """Normalize a `.cpc`/image filename for matching `PA280381.cpc` <-> `PA280381.JPG`."""
    base = os.path.basename((name or '').strip().strip('"'))
    return os.path.splitext(base)[0].lower()


def _cpc_referenced_image_name_uploaded(uploaded_file):
    """Return line-1 referenced original image from an uploaded `.cpc`; restore stream."""
    try:
        raw = uploaded_file.read()
    except Exception:
        return ''
    try:
        uploaded_file.seek(0)
    except Exception:
        pass
    try:
        text = raw.decode('utf-8', errors='replace') if isinstance(raw, bytes) else str(raw)
    except Exception:
        return ''
    first = ''
    for line in text.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        if line.strip():
            first = line.strip()
            break
    return _cpc_referenced_image_name_from_first_line(first)


def _matching_uploaded_cpce_image_keys(cpce_files, image_files):
    """Return distinct original-image keys shared by uploaded `.cpc` + images.

    Matching uses base filename, case-insensitive; extension may differ. `.cpc`
    name and original image referenced inside `.cpc` are both tried.
    """
    image_keys = {_cpc_match_key(getattr(f, 'name', '')) for f in image_files}
    image_keys.discard('')
    matched_image_keys = set()

    for cpc_file in cpce_files:
        cpc_name = getattr(cpc_file, 'name', '')
        keys = {_cpc_match_key(cpc_name)}
        referenced_name = _cpc_referenced_image_name_uploaded(cpc_file)
        if referenced_name:
            keys.add(_cpc_match_key(referenced_name))
        keys.discard('')
        matched_image_keys.update(keys & image_keys)

    return matched_image_keys


def _matching_saved_cpce_image_keys(saved_cpce_files, extra_image_names=None):
    """Return matching image keys on saved `.cpc`, plus optional newly uploaded images."""
    extra_image_names = extra_image_names or []
    image_keys = {_cpc_match_key(name) for name in extra_image_names}
    image_keys.discard('')

    for cpce in saved_cpce_files:
        if cpce.image:
            try:
                image_name = os.path.basename(cpce.image.name)
            except (ValueError, OSError):
                image_name = ''
            key = _cpc_match_key(image_name)
            if key:
                image_keys.add(key)

    matched_image_keys = set()
    for cpce in saved_cpce_files:
        keys = {
            _cpc_match_key(getattr(cpce, 'name', '')),
            _cpc_match_key(os.path.basename(cpce.file.name)) if cpce.file else '',
        }
        try:
            referenced_name = _cpc_referenced_image_name(cpce.file.path) if cpce.file else ''
            if referenced_name:
                keys.add(_cpc_match_key(referenced_name))
        except (OSError, ValueError):
            pass
        keys.discard('')
        matched_image_keys.update(keys & image_keys)

    return matched_image_keys


def _is_valid_cpc(uploaded_file):
    """Minimal CPCe `.cpc` check: readable text with `npoints` + coordinate rows.

    Does not require any particular point count; the 50-file rule is enforced
    separately per transect. Leaves the file ready to read again.
    """
    try:
        raw = uploaded_file.read()
    except Exception:
        return False
    try:
        uploaded_file.seek(0)
    except Exception:
        pass
    try:
        text = raw.decode('utf-8', errors='replace') if isinstance(raw, bytes) else str(raw)
    except Exception:
        return False
    lines = [ln for ln in text.replace('\r\n', '\n').replace('\r', '\n').split('\n') if ln.strip()]
    if len(lines) < 7:
        return False
    try:
        n = int(float(lines[5].strip()))
    except (ValueError, TypeError):
        return False
    if n < 1:
        return False
    return len(lines) >= 6 + n


@login_required
def transect_cpce_cpc_view(request, pk):
    """Serve a stored CPCe `.cpc` source file as plain text for review."""
    cpce = get_object_or_404(TransectCPCEFile, pk=pk)
    try:
        with open(cpce.file.path, 'rb') as fh:
            data = fh.read()
    except (OSError, ValueError):
        raise Http404("CPCe file not found")
    response = HttpResponse(data, content_type='text/plain; charset=utf-8')
    response['Content-Disposition'] = f'inline; filename="{os.path.basename(cpce.file.name)}"'
    return response


@login_required
def transect_cpce_cpc_preview(request, pk):
    """CPCe-style `.cpc` viewer: original image (if uploaded) + point overlay + annotations."""
    cpce = get_object_or_404(TransectCPCEFile, pk=pk)
    try:
        with open(cpce.file.path, 'rb') as fh:
            text = fh.read().decode('utf-8', errors='replace')
    except (OSError, ValueError):
        raise Http404("CPCe file not found")
    data = _parse_cpc_text(text)
    template = 'cpce_cpc_viewer_embed.html' if request.GET.get('embed') else 'cpce_cpc_viewer.html'
    return render(request, template, {
        'name': cpce.name or cpce.file.name,
        'image_url': cpce.image.url if cpce.image else '',
        'raw_url': f'/assessment/cpce-cpc/{cpce.pk}/',
        'data': data,
    })


@login_required
@contributor_required
def pending_cpce_cpc_view(request, transect_idx, file_idx):
    """Serve a pending (not-yet-saved) `.cpc` from the current session."""
    pending = request.session.get('pending_assessment') or {}
    transects = pending.get('transects') or []
    try:
        t = transects[transect_idx]
        path = (t.get('cpce_cpc_tmps') or [])[file_idx]
        name = (t.get('cpce_cpc_filenames') or [])[file_idx] if file_idx < len(t.get('cpce_cpc_filenames') or []) else os.path.basename(path)
    except (IndexError, KeyError, TypeError):
        raise Http404("CPCe file not found")
    if not os.path.exists(path):
        raise Http404("CPCe file not found")
    with open(path, 'rb') as fh:
        data = fh.read()
    response = HttpResponse(data, content_type='text/plain; charset=utf-8')
    response['Content-Disposition'] = f'inline; filename="{os.path.basename(name)}"'
    return response


@login_required
@contributor_required
def pending_cpce_cpc_preview(request, transect_idx, file_idx):
    """CPCe-style viewer for a pending `.cpc` + matching original image before saving."""
    pending = request.session.get('pending_assessment') or {}
    transects = pending.get('transects') or []
    try:
        t = transects[transect_idx]
        cpce_tmps = t.get('cpce_cpc_tmps') or []
        cpce_names = t.get('cpce_cpc_filenames') or []
        cpce_path = cpce_tmps[file_idx]
        name = cpce_names[file_idx] if file_idx < len(cpce_names) else os.path.basename(cpce_path)
    except (IndexError, KeyError, TypeError):
        raise Http404("CPCe file not found")
    if not os.path.exists(cpce_path):
        raise Http404("CPCe file not found")
    with open(cpce_path, 'rb') as fh:
        text = fh.read().decode('utf-8', errors='replace')
    data = _parse_cpc_text(text)
    image_url = ''
    image_tmps = t.get('cpce_image_tmps') or []
    image_names = t.get('cpce_image_filenames') or []
    image_map = {_cpc_match_key(n): (p, n) for p, n in zip(image_tmps, image_names)}
    keys = {_cpc_match_key(name), _cpc_match_key(os.path.basename(cpce_path)), _cpc_match_key(_cpc_referenced_image_name(cpce_path))}
    img = next((image_map[k] for k in keys if k in image_map), None)
    if img:
        img_idx = image_tmps.index(img[0]) if img[0] in image_tmps else None
        if img_idx is not None:
            image_url = f'/assessment/pending-cpce-image/{transect_idx}/{img_idx}/'
    return render(request, 'cpce_cpc_viewer.html', {
        'name': name,
        'image_url': image_url,
        'raw_url': f'/assessment/pending-cpce-cpc/{transect_idx}/{file_idx}/',
        'data': data,
    })


@login_required
@contributor_required
def pending_cpce_image_view(request, transect_idx, file_idx):
    """Serve a pending original CPCe source image from the current session."""
    pending = request.session.get('pending_assessment') or {}
    transects = pending.get('transects') or []
    try:
        t = transects[transect_idx]
        path = (t.get('cpce_image_tmps') or [])[file_idx]
    except (IndexError, KeyError, TypeError):
        raise Http404("CPCe image not found")
    if not os.path.exists(path):
        raise Http404("CPCe image not found")
    content_type = 'image/jpeg'
    lower = path.lower()
    if lower.endswith('.png'):
        content_type = 'image/png'
    response = FileResponse(open(path, 'rb'), content_type=content_type)
    return response


def _uploaded_file_from_path(path, name=None, content_type=None):
    """Recreate an uploaded file from a staged draft upload."""
    if not path or not os.path.exists(path):
        return None
    with open(path, 'rb') as fh:
        raw = fh.read()
    return SimpleUploadedFile(name or os.path.basename(path), raw, content_type=content_type)


def _restore_staged_transect_uploads(request):
    """Use staged Save Draft uploads when no replacement files were chosen."""
    pt = request.session.get('pending_transect') or {}

    excel_file = request.FILES.get('excel')
    if not excel_file:
        staged_excel = pt.get('staged_excel_tmp')
        if staged_excel and os.path.exists(staged_excel):
            excel_file = _uploaded_file_from_path(
                staged_excel,
                pt.get('staged_excel_filename') or os.path.basename(staged_excel),
            )

    cpce_cpc_files = request.FILES.getlist('cpce_cpc')
    if not cpce_cpc_files:
        staged_paths = pt.get('staged_cpce_cpc_tmps') or []
        staged_names = pt.get('staged_cpce_cpc_filenames') or []
        cpce_cpc_files = [
            _uploaded_file_from_path(
                p,
                staged_names[i] if i < len(staged_names) else os.path.basename(p),
                content_type='text/plain',
            )
            for i, p in enumerate(staged_paths)
            if p and os.path.exists(p)
        ]

    cpce_image_files = request.FILES.getlist('cpce_images')
    if not cpce_image_files:
        staged_paths = pt.get('staged_cpce_image_tmps') or []
        staged_names = pt.get('staged_cpce_image_filenames') or []
        cpce_image_files = [
            _uploaded_file_from_path(
                p,
                staged_names[i] if i < len(staged_names) else os.path.basename(p),
            )
            for i, p in enumerate(staged_paths)
            if p and os.path.exists(p)
        ]

    return excel_file, cpce_cpc_files, cpce_image_files


def _stage_draft_transect_files(request, tmp_dir, draft):
    """Stage any uploaded in-progress transect files without validating them."""
    tmp_dir = tmp_dir or tempfile.mkdtemp()
    os.makedirs(tmp_dir, exist_ok=True)
    transect_number = draft.get('transect_number') or 1
    root = os.path.join(tmp_dir, f't{transect_number}_draft_saved')

    def write_upload(uploaded, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as out:
            for chunk in uploaded.chunks():
                out.write(chunk)

    excel_file = request.FILES.get('excel')
    if excel_file:
        ext = os.path.splitext(excel_file.name)[1] or '.xlsx'
        excel_path = os.path.join(root, 'excel' + ext)
        write_upload(excel_file, excel_path)
        draft['staged_excel_tmp'] = excel_path
        draft['staged_excel_filename'] = excel_file.name

    cpc_files = request.FILES.getlist('cpce_cpc')
    if cpc_files:
        cpc_dir = os.path.join(root, 'cpce_cpc')
        shutil.rmtree(cpc_dir, ignore_errors=True)
        os.makedirs(cpc_dir, exist_ok=True)
        staged_paths, staged_names = [], []
        for n, uploaded in enumerate(cpc_files):
            path = os.path.join(cpc_dir, f'cpce_{n}.cpc')
            write_upload(uploaded, path)
            staged_paths.append(path)
            staged_names.append(uploaded.name)
        draft['staged_cpce_cpc_tmps'] = staged_paths
        draft['staged_cpce_cpc_filenames'] = staged_names

    image_files = request.FILES.getlist('cpce_images')
    if image_files:
        image_dir = os.path.join(root, 'cpce_images')
        shutil.rmtree(image_dir, ignore_errors=True)
        os.makedirs(image_dir, exist_ok=True)
        staged_paths, staged_names = [], []
        for n, uploaded in enumerate(image_files):
            ext = os.path.splitext(uploaded.name)[1].lower() or '.jpg'
            path = os.path.join(image_dir, f'img_{n}{ext}')
            write_upload(uploaded, path)
            staged_paths.append(path)
            staged_names.append(uploaded.name)
        draft['staged_cpce_image_tmps'] = staged_paths
        draft['staged_cpce_image_filenames'] = staged_names

    return draft, tmp_dir


def _capture_pending_transect_from_post(request):
    """Capture raw in-progress transect fields for Save Draft without validating them."""
    pending = request.session.get('pending_assessment') or {}
    existing = request.session.get('pending_transect') or {}
    posted = request.POST

    def value(key, default=''):
        return posted.get(key, existing.get(key, default))

    index_raw = (posted.get('index') or '').strip()
    idx = int(index_raw) if index_raw.isdigit() else existing.get('transect_index')
    editing = bool(existing.get('editing')) or bool(index_raw)
    transects = pending.get('transects') or []
    transect_number = len(transects) + 1
    if existing.get('transect_number'):
        transect_number = existing.get('transect_number')
    if editing and isinstance(idx, int) and 0 <= idx < len(transects):
        transect_number = transects[idx].get('transect_number', idx + 1)

    depth = value('depth', 'shallow') or 'shallow'

    return {
        **existing,
        'transect_number': transect_number,
        'depth': depth,
        'start_lat': value('start_lat'),
        'start_lng': value('start_lng'),
        'end_lat': value('end_lat'),
        'end_lng': value('end_lng'),
        'length': value('length'),
        'depth_m': value('depth_m'),
        'sheet': value('sheet'),
        'editing': editing,
        'transect_index': idx,
    }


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

        if action == 'save_draft':
            pending_transect = _capture_pending_transect_from_post(request)
            tmp_dir = pending.get('tmp_dir') or tempfile.mkdtemp()
            pending['tmp_dir'] = tmp_dir
            pending_transect, tmp_dir = _stage_draft_transect_files(request, tmp_dir, pending_transect)
            request.session['pending_assessment'] = pending
            request.session['pending_transect'] = pending_transect
            _persist_assessment_draft(request, pending, 'transects')
            messages.success(request, 'Draft saved. You can find it in your assessment list and keep editing before submitting.')
            return redirect('add_transect')

        if action == 'edit':
            idx = int(request.POST.get('index', 0))
            if 0 <= idx < len(pending['transects']):
                t = dict(pending['transects'][idx])
                t['editing'] = True
                t['transect_index'] = idx
                request.session['pending_transect'] = t
                request.session['pending_assessment'] = pending
            return redirect('add_transect')

        if action == 'update':
            # Edit an already-added pending transect; keep its Excel + `.cpc` + images
            # unless the user explicitly uploads replacements.
            idx = int(request.POST.get('index', 0))
            if not (0 <= idx < len(pending['transects'])):
                messages.error(request, 'Invalid transect.')
                return redirect('add_transect')
            existing = pending['transects'][idx]

            # Recover display names for sessions saved before the filename lists existed.
            if not existing.get('cpce_cpc_filenames') and existing.get('cpce_cpc_tmps'):
                existing['cpce_cpc_filenames'] = [
                    os.path.basename(p) for p in existing['cpce_cpc_tmps']]
            if not existing.get('cpce_image_filenames') and existing.get('cpce_image_tmps'):
                existing['cpce_image_filenames'] = [
                    os.path.basename(p) for p in existing['cpce_image_tmps']]

            depth = request.POST.get('depth', existing.get('depth', 'shallow'))
            if depth not in ('shallow', 'deep', 'na'):
                depth = 'shallow'

            # Validate the 4 coordinate fields.
            coord_vals = {
                'start_lat': request.POST.get('start_lat', existing.get('start_lat')),
                'start_lng': request.POST.get('start_lng', existing.get('start_lng')),
                'end_lat': request.POST.get('end_lat', existing.get('end_lat')),
                'end_lng': request.POST.get('end_lng', existing.get('end_lng')),
            }
            coord_errors = []
            for field_name, val in coord_vals.items():
                mn, mx = (-90, 90) if field_name.endswith('lat') else (-180, 180)
                if not val or str(val).strip() == '':
                    coord_errors.append(f'{field_name.replace("_", " ").title()} is required.')
                else:
                    try:
                        num = float(val)
                        if num < mn or num > mx:
                            coord_errors.append(f'{field_name.replace("_", " ").title()} must be between {mn} and {mx}.')
                    except (TypeError, ValueError):
                        coord_errors.append(f'{field_name.replace("_", " ").title()} must be a valid number.')
            if coord_errors:
                messages.error(request, 'Invalid coordinates. ' + ' '.join(coord_errors))
                return redirect('add_transect')

            duplicate_idx = _find_duplicate_transect_coordinate(coord_vals, pending['transects'], exclude_idx=idx)
            if duplicate_idx is not None:
                match = pending['transects'][duplicate_idx]
                current_num = existing.get('transect_number', idx + 1)
                match_num = match.get('transect_number', duplicate_idx + 1)
                messages.error(request, _transect_coordinate_duplicate_message(current_num, match_num))
                return redirect('add_transect')

            length = (request.POST.get('length') or '').strip()
            depth_m = (request.POST.get('depth_m') or '').strip()
            for label, val, mx in (('Length', length, 10000), ('Depth', depth_m, 500)):
                if val:
                    try:
                        num = float(val)
                        if num < 0 or num > mx:
                            messages.error(request, f'{label} must be between 0 and {mx}.')
                            return redirect('add_transect')
                    except (TypeError, ValueError):
                        messages.error(request, f'{label} must be a valid number.')
                        return redirect('add_transect')

            # Optional replacement uploads; Save Draft can stage replacements too.
            excel_file, cpce_cpc_files, cpce_image_files = _restore_staged_transect_uploads(request)
            new_sheet = (request.POST.get('sheet') or '').strip()

            if excel_file:
                if excel_file.size > 5 * 1024 * 1024:
                    messages.error(request, f'Excel file "{excel_file.name}" must be under 5 MB.')
                    return redirect('add_transect')
                if not excel_file.name.lower().endswith(('.xlsx', '.xls')):
                    messages.error(request, f'File "{excel_file.name}" is not a valid Excel file.')
                    return redirect('add_transect')
            if cpce_cpc_files:
                if len(cpce_cpc_files) < 50:
                    messages.error(request, f'Upload 50 or more CPCe .cpc files when replacing them (you selected {len(cpce_cpc_files)}).')
                    return redirect('add_transect')
                for cpce_file in cpce_cpc_files:
                    if not cpce_file.name.lower().endswith('.cpc'):
                        messages.error(request, f'File "{cpce_file.name}" is not a CPCe .cpc file.')
                        return redirect('add_transect')
                    if cpce_file.size > 5 * 1024 * 1024:
                        messages.error(request, f'CPCe file "{cpce_file.name}" must be under 5 MB.')
                        return redirect('add_transect')
                    if not _is_valid_cpc(cpce_file):
                        messages.error(request, f'CPCe file "{cpce_file.name}" is not a valid CPCe .cpc (no readable point data).')
                        return redirect('add_transect')
            for img_file in cpce_image_files:
                if not img_file.name.lower().endswith(('.jpg', '.jpeg', '.png')):
                    messages.error(request, f'CPCe source image "{img_file.name}" must be .JPG, .JPEG, or .PNG.')
                    return redirect('add_transect')
                if img_file.size > 25 * 1024 * 1024:
                    messages.error(request, f'CPCe source image "{img_file.name}" must be under 25 MB.')
                    return redirect('add_transect')

            tmp_dir = pending['tmp_dir']
            tmp_key = existing.get('tmp_key') or existing.get('transect_number') or (idx + 1)
            changes = {
                'depth': depth,
                'start_lat': coord_vals['start_lat'],
                'start_lng': coord_vals['start_lng'],
                'end_lat': coord_vals['end_lat'],
                'end_lng': coord_vals['end_lng'],
                'length': length,
                'depth_m': depth_m,
            }

            replaced = []
            if excel_file:
                ext = os.path.splitext(excel_file.name)[1]
                excel_path = os.path.join(tmp_dir, f't{tmp_key}{ext}')
                with open(excel_path, 'wb') as f:
                    for chunk in excel_file.chunks():
                        f.write(chunk)
                parsed = parse_cpce_workbook(
                    excel_path, existing.get('transect_number') or tmp_key,
                    sheet_name=new_sheet or None)
                if parsed is None:
                    messages.error(request, 'Could not read the new Excel file (no CPCe RESULTS SUMMARY CHART). The existing Excel file was kept.')
                    return redirect('add_transect')
                species_list = coral_species(parsed)
                for _sp in species_list:
                    _sp['display_sub_category'] = Species._sentence_case(_sp['name'])
                    _sp['display_major_category'] = Species._sentence_case(
                        CODE_FAMILY.get(_sp['code'], 'OTHER CORALS WITH NO SPECIFIC GENUS'))
                    _sp['cover'] = _sp['percent']
                changes.update({
                    'excel_filename': excel_file.name,
                    'excel_tmp': excel_path,
                    'sheet_name': parsed.get('sheet') or new_sheet,
                    'species': species_list,
                    'summary': {'major': parsed['major'], 'total_points': parsed['total_points']},
                })
                replaced.append('Excel')

            if cpce_cpc_files:
                existing_cpc_dir = None
                if existing.get('cpce_cpc_tmps'):
                    existing_cpc_dir = os.path.dirname(existing['cpce_cpc_tmps'][0])
                cpce_tmp_dir = existing_cpc_dir or os.path.join(tmp_dir, f't{tmp_key}_cpce_cpc')
                os.makedirs(cpce_tmp_dir, exist_ok=True)
                # Clear old temp files so stale files cannot linger.
                for old in os.listdir(cpce_tmp_dir):
                    if old.lower().endswith('.cpc'):
                        try:
                            os.remove(os.path.join(cpce_tmp_dir, old))
                        except OSError:
                            pass
                cpce_cpc_tmps, cpce_cpc_filenames = [], []
                for n, cpce_file in enumerate(cpce_cpc_files):
                    cpce_path = os.path.join(cpce_tmp_dir, f'cpce_{n}.cpc')
                    with open(cpce_path, 'wb') as f:
                        for chunk in cpce_file.chunks():
                            f.write(chunk)
                    cpce_cpc_tmps.append(cpce_path)
                    cpce_cpc_filenames.append(cpce_file.name)
                changes.update({
                    'cpce_cpc_tmps': cpce_cpc_tmps,
                    'cpce_cpc_filenames': cpce_cpc_filenames,
                })
                replaced.append(f'{len(cpce_cpc_files)} .cpc files')

            if cpce_image_files:
                existing_img_dir = None
                if existing.get('cpce_image_tmps'):
                    existing_img_dir = os.path.dirname(existing['cpce_image_tmps'][0])
                cpce_image_tmp_dir = existing_img_dir or os.path.join(tmp_dir, f't{tmp_key}_cpce_images')
                os.makedirs(cpce_image_tmp_dir, exist_ok=True)
                for old in os.listdir(cpce_image_tmp_dir):
                    if old.lower().rsplit('.', 1)[-1] in ('jpg', 'jpeg', 'png'):
                        try:
                            os.remove(os.path.join(cpce_image_tmp_dir, old))
                        except OSError:
                            pass
                cpce_image_tmps, cpce_image_filenames = [], []
                for n, img_file in enumerate(cpce_image_files):
                    img_ext = os.path.splitext(img_file.name)[1].lower()
                    img_path = os.path.join(cpce_image_tmp_dir, f'img_{n}{img_ext}')
                    with open(img_path, 'wb') as f:
                        for chunk in img_file.chunks():
                            f.write(chunk)
                    cpce_image_tmps.append(img_path)
                    cpce_image_filenames.append(img_file.name)
                changes.update({
                    'cpce_image_tmps': cpce_image_tmps,
                    'cpce_image_filenames': cpce_image_filenames,
                })
                replaced.append(f'{len(cpce_image_filenames)} images')

            existing.update(changes)
            pending['transects'][idx] = existing
            request.session['pending_assessment'] = pending
            request.session.pop('pending_transect', None)
            kept = (f'kept its existing Excel file and {len(existing.get("cpce_cpc_filenames") or [])} .cpc files'
                    if not replaced else 'replaced: ' + ', '.join(replaced))
            messages.success(request, f'Transect {existing.get("transect_number", idx + 1)} updated ({kept}).')
            return redirect(f'{reverse("add_transect")}#transect-card-{idx}')

        if action == 'add':
            # One CPCe Excel + one depth (Shallow / Deep / N/A) + one set of coords + length.
            depth = request.POST.get('depth', 'shallow')
            if depth not in ('shallow', 'deep', 'na'):
                depth = 'shallow'
            excel_file, cpce_cpc_files, cpce_image_files = _restore_staged_transect_uploads(request)
            start_lat = request.POST.get('start_lat')
            start_lng = request.POST.get('start_lng')
            end_lat = request.POST.get('end_lat')
            end_lng = request.POST.get('end_lng')
            length = (request.POST.get('length') or '').strip()
            depth_m = (request.POST.get('depth_m') or '').strip()
            sheet = (request.POST.get('sheet') or '').strip()

            def _save_pending():
                pending_transect = dict(request.session.get('pending_transect') or {})
                pending_transect.update({
                    'depth': depth, 'start_lat': start_lat, 'start_lng': start_lng,
                    'end_lat': end_lat, 'end_lng': end_lng, 'length': length, 'depth_m': depth_m,
                    'sheet': sheet,
                })
                request.session['pending_transect'] = pending_transect

            if not excel_file:
                messages.error(request, 'A CPCe Excel file is required.')
                _save_pending()
                return redirect('add_transect')
            if excel_file.size > 5 * 1024 * 1024:
                messages.error(request, f'Excel file "{excel_file.name}" must be under 5 MB.')
                _save_pending()
                return redirect('add_transect')
            if not excel_file.name.lower().endswith(('.xlsx', '.xls')):
                messages.error(request, f'File "{excel_file.name}" is not a valid Excel file.')
                _save_pending()
                return redirect('add_transect')

            # CPCe `.cpc` source files: one per CPCe-annotated image; at least 50 per transect.
            if len(cpce_cpc_files) < 50:
                messages.error(request, f'Upload 50 or more CPCe .cpc files for this transect (you selected {len(cpce_cpc_files)}).')
                _save_pending()
                return redirect('add_transect')
            for cpce_file in cpce_cpc_files:
                if not cpce_file.name.lower().endswith('.cpc'):
                    messages.error(request, f'File "{cpce_file.name}" is not a CPCe .cpc file.')
                    _save_pending()
                    return redirect('add_transect')
                if cpce_file.size > 5 * 1024 * 1024:
                    messages.error(request, f'CPCe file "{cpce_file.name}" must be under 5 MB.')
                    _save_pending()
                    return redirect('add_transect')
                if not _is_valid_cpc(cpce_file):
                    messages.error(request, f'CPCe file "{cpce_file.name}" is not a valid CPCe .cpc (no readable point data).')
                    _save_pending()
                    return redirect('add_transect')

            # Optional original CPCe source images (.JPG/.JPEG/.PNG), matched by base filename.
            for img_file in cpce_image_files:
                if not img_file.name.lower().endswith(('.jpg', '.jpeg', '.png')):
                    messages.error(request, f'CPCe source image "{img_file.name}" must be .JPG, .JPEG, or .PNG.')
                    _save_pending()
                    return redirect('add_transect')
                if img_file.size > 25 * 1024 * 1024:
                    messages.error(request, f'CPCe source image "{img_file.name}" must be under 25 MB.')
                    _save_pending()
                    return redirect('add_transect')

            matching_image_count = len(_matching_uploaded_cpce_image_keys(cpce_cpc_files, cpce_image_files))
            if matching_image_count < 50:
                messages.error(
                    request,
                    'At least 50 CPCe `.cpc` + matching original image pairs are required. '
                    f'You selected {len(cpce_cpc_files)} `.cpc` and {len(cpce_image_files)} images; '
                    f'only {matching_image_count} matching base filenames. '
                    f'Missing {50 - matching_image_count}. Extra `.cpc` / images are okay once 50 matching pairs exist.'
                )
                _save_pending()
                return redirect('add_transect')

            # Validate the 4 coordinate fields.
            coord_fields = [
                ('start_lat', start_lat, -90, 90),
                ('start_lng', start_lng, -180, 180),
                ('end_lat', end_lat, -90, 90),
                ('end_lng', end_lng, -180, 180),
            ]
            coord_errors = []
            for field_name, val, mn, mx in coord_fields:
                if not val or val.strip() == '':
                    coord_errors.append(f'{field_name.replace("_", " ").title()} is required.')
                else:
                    try:
                        num = float(val)
                        if num < mn or num > mx:
                            coord_errors.append(f'{field_name.replace("_", " ").title()} must be between {mn} and {mx}.')
                    except (TypeError, ValueError):
                        coord_errors.append(f'{field_name.replace("_", " ").title()} must be a valid number.')
            if coord_errors:
                messages.error(request, 'Invalid coordinates. ' + ' '.join(coord_errors))
                _save_pending()
                return redirect('add_transect')

            candidate = {
                'start_lat': start_lat, 'start_lng': start_lng,
                'end_lat': end_lat, 'end_lng': end_lng,
            }
            duplicate_idx = _find_duplicate_transect_coordinate(candidate, pending['transects'])
            if duplicate_idx is not None:
                match = pending['transects'][duplicate_idx]
                current_num = len(pending['transects']) + 1
                match_num = match.get('transect_number', duplicate_idx + 1)
                messages.error(request, _transect_coordinate_duplicate_message(current_num, match_num))
                _save_pending()
                return redirect('add_transect')

            # Validate optional length / estimated depth.
            for label, val, mx in (('Length', length, 10000), ('Depth', depth_m, 500)):
                if val:
                    try:
                        num = float(val)
                        if num < 0 or num > mx:
                            messages.error(request, f'{label} must be between 0 and {mx}.')
                            _save_pending()
                            return redirect('add_transect')
                    except (TypeError, ValueError):
                        messages.error(request, f'{label} must be a valid number.')
                        _save_pending()
                        return redirect('add_transect')

            tmp_dir = pending['tmp_dir']
            t_num = len(pending['transects']) + 1

            # Save the CPCe Excel to the temp directory.
            ext = os.path.splitext(excel_file.name)[1]
            excel_path = os.path.join(tmp_dir, f't{t_num}{ext}')
            with open(excel_path, 'wb') as f:
                for chunk in excel_file.chunks():
                    f.write(chunk)

            # Save all CPCe `.cpc` source files for this transect (at least 50; extras are retained).
            cpce_tmp_dir = os.path.join(tmp_dir, f't{t_num}_cpce_cpc')
            os.makedirs(cpce_tmp_dir, exist_ok=True)
            cpce_cpc_tmps = []
            cpce_cpc_filenames = []
            for idx, cpce_file in enumerate(cpce_cpc_files):
                cpce_path = os.path.join(cpce_tmp_dir, f'cpce_{idx}.cpc')
                with open(cpce_path, 'wb') as f:
                    for chunk in cpce_file.chunks():
                        f.write(chunk)
                cpce_cpc_tmps.append(cpce_path)
                cpce_cpc_filenames.append(cpce_file.name)

            # Save optional original source images.
            cpce_image_tmp_dir = os.path.join(tmp_dir, f't{t_num}_cpce_images')
            os.makedirs(cpce_image_tmp_dir, exist_ok=True)
            cpce_image_tmps = []
            cpce_image_filenames = []
            for idx, img_file in enumerate(cpce_image_files):
                img_ext = os.path.splitext(img_file.name)[1].lower()
                img_path = os.path.join(cpce_image_tmp_dir, f'img_{idx}{img_ext}')
                with open(img_path, 'wb') as f:
                    for chunk in img_file.chunks():
                        f.write(chunk)
                cpce_image_tmps.append(img_path)
                cpce_image_filenames.append(img_file.name)

            parsed = parse_cpce_workbook(excel_path, t_num, sheet_name=sheet or None)
            if parsed is None:
                if sheet:
                    messages.error(request, f'The sheet "{sheet}" has no CPCe RESULTS SUMMARY CHART. Please choose another sheet.')
                else:
                    messages.error(request, 'Could not read the CPCe Excel file. Please upload a valid CPCe export (.xlsx).')
                _save_pending()
                return redirect('add_transect')

            sheet_name = parsed.get('sheet') or sheet

            species_list = coral_species(parsed)
            for _sp in species_list:
                _sp['display_sub_category'] = Species._sentence_case(_sp['name'])
                _sp['display_major_category'] = Species._sentence_case(
                    CODE_FAMILY.get(_sp['code'], 'OTHER CORALS WITH NO SPECIFIC GENUS'))
                _sp['cover'] = _sp['percent']
            transect_info = {
                'transect_number': t_num,
                'tmp_key': t_num,
                'excel_tmp': excel_path,
                'depth': depth,
                'start_lat': start_lat, 'start_lng': start_lng,
                'end_lat': end_lat, 'end_lng': end_lng,
                'length': length, 'depth_m': depth_m,
                'excel_filename': excel_file.name,
                'sheet_name': sheet_name,
                'species': species_list,
                'summary': {'major': parsed['major'], 'total_points': parsed['total_points']},
                'cpce_cpc_tmps': cpce_cpc_tmps,
                'cpce_cpc_filenames': cpce_cpc_filenames,
                'cpce_image_tmps': cpce_image_tmps,
                'cpce_image_filenames': cpce_image_filenames,
            }

            pending['transects'].append(transect_info)
            request.session['pending_assessment'] = pending
            request.session.pop('pending_transect', None)
            depth_label = dict(Transect.DEPTH_CHOICES).get(depth, depth)
            messages.success(request, f'Transect {t_num} ({depth_label}) added. Add another or proceed to preview.')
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
    if request.GET.get('cancel_edit'):
        request.session.pop('pending_transect', None)
        return redirect('add_transect')
    barangay = None
    if pending.get('barangay_id'):
        barangay = Barangay.objects.filter(id=pending['barangay_id']).first()

    pending_transect = request.session.get('pending_transect', {}) or {}
    sheet_value = pending_transect.get('sheet') or pending_transect.get('sheet_name') or ''
    sheet_names = []
    excel_source = pending_transect.get('staged_excel_tmp') or pending_transect.get('excel_tmp') or ''
    if not excel_source and pending_transect.get('editing'):
        idx = pending_transect.get('transect_index')
        if isinstance(idx, int) and 0 <= idx < len(pending['transects']):
            excel_source = pending['transects'][idx].get('excel_tmp') or ''
    if excel_source and os.path.exists(excel_source):
        try:
            sheets = list_sheets(excel_source) or []
            sheet_names = [s.get('name') for s in sheets if s.get('name')]
            if not sheet_value and sheets:
                sheet_value = next((s.get('name') for s in sheets if s.get('has_summary')), sheets[0].get('name') or '')
        except Exception:
            sheet_names = []

    return render(request, 'contributor/add_transect.html', {
        'pending': pending,
        'transects': pending['transects'],
        'municipalities': Municipality.objects.all(),
        'pending_transect': pending_transect,
        'sheet_value': sheet_value,
        'sheet_names': sheet_names,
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
    species_count = len(t.get('species', []))

    return render(request, 'contributor/confirm_duplicate.html', {
        'transect': t,
        'dup_warnings': dup_warnings,
        'species_count': species_count,
        'pending': pending,
    })


def _methodology_author_from_post(post):
    """Resolve the methodology-author choice from a POST body.

    Returns ``(name_or_None, is_custom)``. ``Other`` maps to the free-text
    ``methodology_author_other`` field.
    """
    raw = (post.get('methodology_author') or '').strip()
    other = (post.get('methodology_author_other') or '').strip()
    if raw == 'other':
        return (other or None), True
    if raw:
        return raw, False
    # Be forgiving when a name was typed but "Other" was not selected.
    if other:
        return other, True
    return None, False


def approved_methodology_author_names():
    """Names of methodology authors attached to approved assessments.

    Only these are offered in the upload/edit pickers, so authors that were
    typed for drafts, rejected, or deleted assessments never linger in the
    selection list.
    """
    return list(
        Assessment.objects.filter(status='approved')
        .exclude(methodology_author__isnull=True)
        .exclude(methodology_author='')
        .values_list('methodology_author', flat=True)
        .distinct()
        .order_by('methodology_author')
    )


def _auth_value(current):
    """Edit-form selection: approved name -> that name; else Other."""
    current = (current or '').strip()
    if not current:
        return ''
    return current if current in approved_methodology_author_names() else 'other'


def methodology_author_options(current=None):
    """Authors offered in the pickers.

    Only authors recorded on **approved** assessments are listed. An author
    that exists solely on a not-yet-approved assessment is not offered, and an
    author removed when its assessment is rejected disappears unless the same
    name is still used on another approved assessment. ``current`` is accepted
    for call-site clarity but never adds an unapproved name; the assessment's
    own value is preserved separately via the "Other" field.
    """
    names = approved_methodology_author_names()
    return [MethodologyAuthor(name=name) for name in names]


def licuanan_health(cover):
    """Licuanan et al. (2020) hard-coral-cover grade (Category A-D)."""
    return hcc_category(cover)


@login_required
@contributor_required
def preview_assessment(request):
    """Step 3: Show all parsed species, validate, let user confirm."""
    pending = request.session.get('pending_assessment')
    if not pending:
        messages.error(request, 'Session expired. Please start again.')
        return redirect('upload_assessment')

    # Collect all unique species across all transects
    all_species = []
    for t in pending['transects']:
        for sp in t.get('species', []):
            family = CODE_FAMILY.get(sp.get('code'), 'OTHER CORALS WITH NO SPECIFIC GENUS')
            all_species.append((sp['name'], family))

    species_validation = validate_species_list(all_species)
    for _sv in species_validation:
        _sv['display_sub_category'] = Species._sentence_case(_sv['sub_category'])
        _sv['display_major_category'] = Species._sentence_case(_sv['major_category'])
    has_new = any(s['status'] in ('new', 'similar') for s in species_validation)
    user_role = request.user.profile.role if hasattr(request.user, 'profile') else 'contributor'

    # Hard-coral-only cover + Licuanan (2020) HCC and diversity grades per
    # transect (the preview shows exactly what will be saved and how it is scored).
    transects = pending['transects']
    for t in transects:
        cover = sum(float(sp.get('cover') or sp.get('percent') or 0)
                    for sp in t.get('species', []))
        t['hard_coral_cover'] = round(cover, 2)
        t['health'] = hcc_category(cover)
        t['taus'] = tau_count(t.get('species', []))
        t['diversity'] = diversity_category(t['taus'])

        # Render only `.cpc` entries that have a matching original image.
        cpc_names = t.get('cpce_cpc_filenames') or []
        cpc_paths = t.get('cpce_cpc_tmps') or []
        image_names = t.get('cpce_image_filenames') or []
        image_keys = {_cpc_match_key(n) for n in image_names}
        viewable = []
        for idx, name in enumerate(cpc_names):
            keys = {_cpc_match_key(name), _cpc_match_key(os.path.basename(name))}
            if idx < len(cpc_paths):
                keys.add(_cpc_match_key(os.path.basename(cpc_paths[idx])))
                keys.add(_cpc_match_key(_cpc_referenced_image_name(cpc_paths[idx])))
            if keys & image_keys:
                viewable.append({'idx': idx, 'name': name})
        t['viewable_cpce_files'] = viewable
    overall_cover = (round(sum(t['hard_coral_cover'] for t in transects) / len(transects), 2)
                     if transects else None)
    overall_health = hcc_category(overall_cover) if overall_cover is not None else None
    overall_taus = tau_count([sp for t in transects for sp in t.get('species', [])])
    overall_diversity = diversity_category(overall_taus)

    profile = getattr(request.user, 'profile', None)
    uploader_name = ((profile.get_full_name() if profile else '')
                     or getattr(request.user, 'email', ''))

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
        'transects': transects,
        'species_validation': species_validation,
        'has_new_species': has_new,
        'user_role': user_role,
        'municipalities': Municipality.objects.all(),
        'contributor_names': contributor_names,
        'uploader_name': uploader_name,
        'overall_cover': overall_cover,
        'overall_health': overall_health,
        'overall_taus': overall_taus,
        'overall_diversity': overall_diversity,
        'overall_summary': _overall_cpce_summary(transects),
        'methodology_display': dict(Assessment.METHODOLOGY_CHOICES).get(pending.get('methodology'), pending.get('methodology')),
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

    if request.POST.get('action') == 'save_draft':
        _persist_assessment_draft(request, pending, 'preview')
        messages.success(request, 'Draft saved. You can find it in your assessment list and keep editing before submitting.')
        return redirect('preview_assessment')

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
        methodology_author=pending.get('methodology_author'),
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
    def _dec(val, places='0.00000001'):
        if val is None or val == '':
            return None
        try:
            return Decimal(str(val)).quantize(Decimal(places), rounding='ROUND_HALF_UP')
        except Exception:
            return None

    for t_info in pending['transects']:
        t_num = t_info['transect_number']
        transect = Transect.objects.create(
            assessment=assessment,
            transect_number=t_num,
            depth=t_info.get('depth', 'shallow'),
            sheet_name=t_info.get('sheet_name') or None,
            start_lat=_dec(t_info.get('start_lat')),
            start_lng=_dec(t_info.get('start_lng')),
            end_lat=_dec(t_info.get('end_lat')),
            end_lng=_dec(t_info.get('end_lng')),
            length=_dec(t_info.get('length'), '0.01'),
            depth_m=_dec(t_info.get('depth_m'), '0.01'),
        )

        # Move the CPCe Excel.
        excel_src = None
        for cand in (os.path.join(pending['tmp_dir'], f't{t_num}.xlsx'),
                     os.path.join(pending['tmp_dir'], f't{t_num}.xls')):
            if os.path.exists(cand):
                excel_src = cand
                break
        if excel_src:
            dest_dir = os.path.join(settings.MEDIA_ROOT, 'assessments', 'transect_excel', str(assessment.id))
            os.makedirs(dest_dir, exist_ok=True)
            ext = os.path.splitext(excel_src)[1]
            dest = os.path.join(dest_dir, f't{t_num}{ext}')
            shutil.move(excel_src, dest)
            transect.excel = os.path.join('assessments', 'transect_excel', str(assessment.id), f't{t_num}{ext}')

        transect.save()

        # Move all staged CPCe `.cpc` source files for this transect.
        cpce_tmps = t_info.get('cpce_cpc_tmps', [])
        cpce_filenames = t_info.get('cpce_cpc_filenames', [])
        if cpce_tmps:
            cpce_dest_dir = os.path.join(settings.MEDIA_ROOT, 'assessments', 'cpce_cpc', str(assessment.id), f't{t_num}')
            os.makedirs(cpce_dest_dir, exist_ok=True)
            cpce_image_tmps = t_info.get('cpce_image_tmps', [])
            cpce_image_filenames = t_info.get('cpce_image_filenames', [])
            image_map = {}
            for img_src, img_name in zip(cpce_image_tmps, cpce_image_filenames):
                image_map.setdefault(_cpc_match_key(img_name), (img_src, img_name))
            img_dest_dir = os.path.join(settings.MEDIA_ROOT, 'assessments', 'cpce_images', str(assessment.id), f't{t_num}')
            for idx, cpce_src in enumerate(cpce_tmps):
                if not os.path.exists(cpce_src):
                    continue
                cpce_dest_name = f'cpce_{idx + 1}.cpc'
                cpce_dest = os.path.join(cpce_dest_dir, cpce_dest_name)
                cpce_name = cpce_filenames[idx] if idx < len(cpce_filenames) else cpce_dest_name
                # Copy first so we can read the `.cpc` to find its original image reference.
                shutil.copy2(cpce_src, cpce_dest)
                keys = {
                    _cpc_match_key(cpce_name),
                    _cpc_match_key(cpce_dest_name),
                    _cpc_match_key(_cpc_referenced_image_name(cpce_src)),
                }
                img_rel = None
                img_src = next((image_map[k][0] for k in keys if k in image_map), None)
                img_orig_name = next((image_map[k][1] for k in keys if k in image_map), None)
                if img_src and os.path.exists(img_src):
                    os.makedirs(img_dest_dir, exist_ok=True)
                    img_ext = os.path.splitext(img_src)[1].lower()
                    img_dest_name = f'cpce_{idx + 1}{img_ext}'
                    img_dest = os.path.join(img_dest_dir, img_dest_name)
                    shutil.copy2(img_src, img_dest)
                    img_rel = os.path.join('assessments', 'cpce_images', str(assessment.id), f't{t_num}', img_dest_name)
                cpce_obj = TransectCPCEFile.objects.create(
                    transect=transect,
                    file=os.path.join('assessments', 'cpce_cpc', str(assessment.id), f't{t_num}', cpce_dest_name),
                    name=cpce_name,
                    order=idx + 1,
                )
                if img_rel:
                    cpce_obj.image = img_rel
                    cpce_obj.save(update_fields=['image'])
            shutil.rmtree(os.path.join(pending['tmp_dir'], f't{t_num}_cpce_cpc'), ignore_errors=True)
            shutil.rmtree(os.path.join(pending['tmp_dir'], f't{t_num}_cpce_images'), ignore_errors=True)

        # Store the CPCe RESULTS SUMMARY CHART now so it is visible even before approval.
        if transect.excel:
            try:
                parsed_t = parse_cpce_workbook(transect.excel.path, transect.transect_number,
                                               sheet_name=transect.sheet_name)
                if parsed_t:
                    transect.summary = {
                        'major': parsed_t['major'],
                        'total_points': parsed_t['total_points'],
                    }
                    transect.save(update_fields=['summary'])
            except Exception:
                pass

    # Cleanup
    tmp_dir = pending.get('tmp_dir')
    if tmp_dir and os.path.exists(tmp_dir):
        shutil.rmtree(tmp_dir, ignore_errors=True)
    request.session.pop('pending_assessment', None)
    _remove_active_assessment_draft(request)
    request.session.pop('pending_transect', None)

    if assessment_status == 'approved':
        species_count = populate_species_from_excel(assessment)
        save_barangay_transect_coords(assessment)
        if pending.get('is_custom_methodology'):
            CustomMethodology.objects.get_or_create(name=pending['methodology'])
        messages.success(request, f'Assessment auto-approved with {len(pending["transects"])} transect(s). {species_count} tau record(s) created.')
    else:
        messages.success(request, f'Assessment submitted for review with {len(pending["transects"])} transect(s). Sub categories will be recorded upon approval.')
    # Remember the methodology author for reuse in the picker.
    if pending.get('methodology_author'):
        MethodologyAuthor.objects.get_or_create(name=pending['methodology_author'])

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
            'depth': btc.depth,
            'start_lat': str(btc.start_lat) if btc.start_lat else None,
            'start_lng': str(btc.start_lng) if btc.start_lng else None,
            'end_lat': str(btc.end_lat) if btc.end_lat else None,
            'end_lng': str(btc.end_lng) if btc.end_lng else None,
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

    start_lat = to_decimal(request.GET.get('start_lat'))
    start_lng = to_decimal(request.GET.get('start_lng'))
    end_lat = to_decimal(request.GET.get('end_lat'))
    end_lng = to_decimal(request.GET.get('end_lng'))

    # Need at least 2 filled to attempt a match
    filled = sum(1 for v in [start_lat, start_lng, end_lat, end_lng] if v is not None)
    if filled < 2:
        return JsonResponse({'match': None})

    match = BarangayTransect.objects.filter(
        barangay_id=barangay_id,
        start_lat=start_lat,
        start_lng=start_lng,
        end_lat=end_lat,
        end_lng=end_lng,
    ).first()

    if match:
        return JsonResponse({
            'match': True,
            'ref_id': match.id,
            'date': match.created_at.strftime('%b %d, %Y') if match.created_at else 'Unknown',
            'source': match.source,
            'depth': match.depth,
            'start_lat': str(match.start_lat) if match.start_lat else None,
            'start_lng': str(match.start_lng) if match.start_lng else None,
            'end_lat': str(match.end_lat) if match.end_lat else None,
            'end_lng': str(match.end_lng) if match.end_lng else None,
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


def _assessment_drafts_for_session(request):
    """Serializable summary rows for all saved session drafts."""
    saved_drafts = request.session.get('assessment_drafts') or []
    draft_assessments = []
    for rec in saved_drafts:
        pending = rec.get('data') or {}
        draft_assessments.append({
            'id': rec.get('id'),
            'label': rec.get('label') or _assessment_draft_label(pending),
            'barangay_name': pending.get('barangay_name') or 'Incomplete location',
            'municipality_name': pending.get('municipality_name') or '',
            'province_name': pending.get('province_name') or '',
            'assessment_date': pending.get('assessment_date') or '',
            'methodology': pending.get('methodology') or '',
            'transect_count': len(pending.get('transects') or []),
            'saved_step': rec.get('saved_step') or 'assessment',
            'updated_at': rec.get('updated_at') or rec.get('created_at') or '',
        })
    draft_assessments.sort(key=lambda d: d.get('updated_at') or '', reverse=True)
    return draft_assessments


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
        'assessment_drafts': _assessment_drafts_for_session(request),
        'has_draft': bool(request.session.get('assessment_drafts') or request.session.get('pending_assessment')),
        'user_role': request.user.profile.role if hasattr(request.user, 'profile') else 'contributor',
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
            if transect.excel and os.path.exists(transect.excel.path):
                parsed = parse_cpce_workbook(transect.excel.path, transect.transect_number,
                                              sheet_name=transect.sheet_name)
                for s in coral_species(parsed or {}):
                    s['depth'] = 'N/A' if transect.depth == 'na' else transect.get_depth_display()
                    s['depth_key'] = transect.depth
                    s['transect_id'] = transect.id
                    s['transect_number'] = transect.transect_number
                    s['display_sub_category'] = Species._sentence_case(s['name'])
                    s['display_major_category'] = Species._sentence_case(
                        CODE_FAMILY.get(s['code'], 'OTHER CORALS WITH NO SPECIFIC GENUS'))
                    s['cover'] = s['percent']
                    parsed_species.append(s)

    _ensure_transect_summaries(transects)
    transects = list(transects)
    total_length = round(sum(
        float(t.length) for t in transects if t.length is not None), 2)
    return render(request, 'contributor/assessment_detail.html', {
        'assessment': assessment,
        'transects': transects,
        'parsed_species': parsed_species,
        'has_species_records': has_species_records,
        'overall_summary': _overall_cpce_summary(transects),
        'total_length': total_length,
        **_assessment_detail_display(assessment, transects, has_species_records),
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
            if transect.excel:
                path = transect.excel.path if hasattr(transect.excel, 'path') else None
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


def _role_assessment_list_url_name(request):
    """Return the assessment list for the current user's workspace."""
    role = getattr(getattr(request.user, 'profile', None), 'role', 'contributor')
    if role == 'admin':
        return 'admin_assessments'
    if role == 'curator':
        return 'curator_assessments'
    return 'my_assessments'


def _role_assessment_detail_url_name(request):
    """Return the assessment detail view for the current user's workspace."""
    role = getattr(getattr(request.user, 'profile', None), 'role', 'contributor')
    if role == 'admin':
        return 'admin_assessment_detail'
    if role == 'curator':
        return 'curator_assessment_detail'
    return 'contributor_assessment_detail'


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
        return redirect(_role_assessment_detail_url_name(request), assessment_id)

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

    transects = assessment.transects.prefetch_related('species_data', 'species_data__species', 'cpce_files').all()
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
            'depth': t.depth,
            'start_lat': str(t.start_lat) if t.start_lat else '',
            'start_lng': str(t.start_lng) if t.start_lng else '',
            'end_lat': str(t.end_lat) if t.end_lat else '',
            'end_lng': str(t.end_lng) if t.end_lng else '',
            'length': str(t.length) if t.length else '',
            'depth_m': str(t.depth_m) if t.depth_m else '',
            'excel_name': os.path.basename(t.excel.name) if t.excel else '',
            'sheet_name': t.sheet_name or '',
            'cpce_count': t.cpce_files.count(),
            'cpce_names': [f.name or os.path.basename(f.file.name) for f in t.cpce_files.all()],
            'cpce_image_count': sum(1 for f in t.cpce_files.all() if f.image),
        }
        db_blocks.append(block)

    errors = []
    if request.method == 'POST':
        municipality_id = request.POST.get('municipality', municipality_id)
        barangay_id = request.POST.get('barangay', barangay_id)
        assessment_date = request.POST.get('assessment_date', '').strip()
        methodology = request.POST.get('methodology', 'photo_quadrat')
        methodology_other = request.POST.get('methodology_other', '').strip()
        methodology_author, _is_custom_methodology_author = _methodology_author_from_post(request.POST)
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
                    'depth': transect.depth,
                }
            else:
                block = {
                    'key': key, 'id': None, 'transect_number': next_new,
                    'remove': remove, 'existing': False, 'transect': None,
                    'depth': 'shallow',
                }
                next_new += 1

            if block['existing'] and block['transect']:
                block['excel_name'] = os.path.basename(block['transect'].excel.name) if block['transect'].excel else ''
            else:
                block['excel_name'] = ''

            depth_val = (request.POST.get(f'{key}_depth') or '').strip()
            if depth_val in ('shallow', 'deep', 'na'):
                block['depth'] = depth_val
            for part in ('start_lat', 'start_lng', 'end_lat', 'end_lng'):
                block[part] = request.POST.get(f'{key}_{part}')
            block['length'] = (request.POST.get(f'{key}_length') or '').strip()
            block['depth_m'] = (request.POST.get(f'{key}_depth_m') or '').strip()
            block['sheet_name'] = (request.POST.get(f'{key}_sheet') or '').strip()
            block['cpce_cpc_files'] = request.FILES.getlist(f'{key}_cpce_cpc')
            block['cpce_image_files'] = request.FILES.getlist(f'{key}_cpce_images')
            existing_cpce = list(block['transect'].cpce_files.all()) if (block['existing'] and block['transect']) else []
            block['cpce_existing_count'] = len(existing_cpce)
            block['cpce_count'] = len(block['cpce_cpc_files']) if block['cpce_cpc_files'] else len(existing_cpce)
            block['cpce_names'] = [f.name for f in block['cpce_cpc_files']] if block['cpce_cpc_files'] else [
                (f.name or os.path.basename(f.file.name)) for f in existing_cpce]
            block['cpce_image_count'] = (
                len(block['cpce_image_files']) if block['cpce_image_files']
                else sum(1 for f in existing_cpce if f.image)
            )
            block['cpce_replaced'] = bool(block['cpce_cpc_files'])
            blocks.append(block)

        if not blocks:
            errors.append('At least one transect is required.')
        else:
            for block in blocks:
                if block['remove']:
                    continue
                # Coordinate validation (reuse add_transect rules)
                coord_fields = [
                    ('start_lat', -90, 90), ('start_lng', -180, 180),
                    ('end_lat', -90, 90), ('end_lng', -180, 180),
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
                for label, val, mx in (('Length', block.get('length'), 10000), ('Depth', block.get('depth_m'), 500)):
                    if val and val.strip() != '':
                        try:
                            num = float(val)
                            if num < 0 or num > mx:
                                errors.append(f'Transect {block["transect_number"]}: {label} must be between 0 and {mx} meters.')
                        except (TypeError, ValueError):
                            errors.append(f'Transect {block["transect_number"]}: {label} must be a valid number.')
                # Excel file (existing transects keep current file unless replaced;
                # new transects require one CPCe Excel file)
                f = request.FILES.get(f'{block["key"]}_excel')
                block['excel_file'] = f
                if f:
                    if f.size > 5 * 1024 * 1024:
                        errors.append(f'Excel file "{f.name}" must be under 5 MB.')
                    if not f.name.lower().endswith(('.xlsx', '.xls')):
                        errors.append(f'File "{f.name}" is not a valid Excel file.')
                    elif f.size <= 5 * 1024 * 1024:
                        content_errors = _excel_content_errors(f, block.get('sheet_name'))
                        if content_errors:
                            errors.append(f'Transect {block["transect_number"]}: Invalid Excel file - {" | ".join(content_errors)}.')
                elif not block['existing']:
                    errors.append(f'Transect {block["transect_number"]}: A CPCe Excel file is required for a new transect.')

                # CPCe `.cpc` source files: at least 50 per transect. A replacement
                # upload must contain at least that many; otherwise the existing set is kept.
                cpc_files = block.get('cpce_cpc_files') or []
                image_files = block.get('cpce_image_files') or []
                if cpc_files:
                    if len(cpc_files) < 50:
                        errors.append(f'Transect {block["transect_number"]}: Upload 50 or more CPCe .cpc files when replacing them (you selected {len(cpc_files)}).')
                    for cf in cpc_files:
                        if not cf.name.lower().endswith('.cpc'):
                            errors.append(f'Transect {block["transect_number"]}: "{cf.name}" is not a CPCe .cpc file.')
                        elif cf.size > 5 * 1024 * 1024:
                            errors.append(f'Transect {block["transect_number"]}: CPCe file "{cf.name}" must be under 5 MB.')
                        elif not _is_valid_cpc(cf):
                            errors.append(f'Transect {block["transect_number"]}: "{cf.name}" is not a valid CPCe .cpc (no readable point data).')
                    matching_image_count = len(_matching_uploaded_cpce_image_keys(cpc_files, image_files))
                    if matching_image_count < 50:
                        errors.append(
                            f'Transect {block["transect_number"]}: At least 50 matching `.cpc` + original image pairs are required. '
                            f'You selected {len(cpc_files)} `.cpc` and {len(image_files)} images; only {matching_image_count} matching base filenames.'
                        )
                else:
                    existing_cpce = list(block['transect'].cpce_files.all()) if block.get('existing') and block.get('transect') else []
                    extra_image_names = [f.name for f in image_files]
                    matching_image_count = len(_matching_saved_cpce_image_keys(existing_cpce, extra_image_names))
                    total_cpc_count = len(existing_cpce)
                    if total_cpc_count < 50:
                        errors.append(
                            f'Transect {block["transect_number"]}: 50 or more CPCe .cpc files are required '
                            f'(currently {total_cpc_count}). Upload {50 - total_cpc_count} more.'
                        )
                    if matching_image_count < 50:
                        errors.append(
                            f'Transect {block["transect_number"]}: At least 50 matching `.cpc` + original image pairs are required. '
                            f'Currently {matching_image_count} matching base filenames; add matching originals for {50 - matching_image_count} `.cpc`.'
                        )
                for imf in (block.get('cpce_image_files') or []):
                    if not imf.name.lower().endswith(('.jpg', '.jpeg', '.png')):
                        errors.append(f'Transect {block["transect_number"]}: CPCe source image "{imf.name}" must be .JPG, .JPEG, or .PNG.')
                    elif imf.size > 25 * 1024 * 1024:
                        errors.append(f'Transect {block["transect_number"]}: CPCe source image "{imf.name}" must be under 25 MB.')

            # Every active transect in this assessment must have distinct
            # start/end coordinates. Check all existing + new transects together;
            # removed transects are ignored. Reverse-direction duplicates count.
            reported_pairs = set()
            for idx, block in enumerate(blocks):
                if block['remove']:
                    continue
                match_idx = _find_duplicate_transect_coordinate(block, blocks, exclude_idx=idx)
                if match_idx is None:
                    continue
                pair = tuple(sorted((idx, match_idx)))
                if pair in reported_pairs:
                    continue
                reported_pairs.add(pair)
                match = blocks[match_idx]
                current_num = block.get('transect_number', idx + 1)
                match_num = match.get('transect_number', match_idx + 1)
                errors.append(_transect_coordinate_duplicate_message(current_num, match_num))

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
            f = block.get('excel_file')
            if f:
                ext = os.path.splitext(f.name)[1]
                p = os.path.join(stash_dir, f'{block["key"]}{ext}')
                with open(p, 'wb') as fh:
                    for chunk in f.chunks():
                        fh.write(chunk)
                block['stash_path'] = p
            else:
                block['stash_path'] = None

            cpce_paths, cpce_names = [], []
            for i, cf in enumerate(block.get('cpce_cpc_files') or []):
                dest = os.path.join(stash_dir, f'{block["key"]}_cpc_{i}.cpc')
                with open(dest, 'wb') as fh:
                    for chunk in cf.chunks():
                        fh.write(chunk)
                cpce_paths.append(dest)
                cpce_names.append(cf.name)
            block['cpce_cpc_paths'] = cpce_paths
            block['cpce_cpc_filenames'] = cpce_names

            image_paths, image_names = [], []
            for i, imf in enumerate(block.get('cpce_image_files') or []):
                ext = os.path.splitext(imf.name)[1].lower()
                dest = os.path.join(stash_dir, f'{block["key"]}_img_{i}{ext}')
                with open(dest, 'wb') as fh:
                    for chunk in imf.chunks():
                        fh.write(chunk)
                image_paths.append(dest)
                image_names.append(imf.name)
            block['cpce_image_paths'] = image_paths
            block['cpce_image_filenames'] = image_names

        stash_blocks = []
        for block in blocks:
            stash_blocks.append({
                'key': block['key'],
                'id': block['id'],
                'transect_number': block['transect_number'],
                'remove': bool(block['remove']),
                'existing': bool(block['existing']),
                'depth': block.get('depth'),
                'excel_name': block.get('excel_name', ''),
                'sheet_name': block.get('sheet_name', ''),
                'start_lat': block.get('start_lat'),
                'start_lng': block.get('start_lng'),
                'end_lat': block.get('end_lat'),
                'end_lng': block.get('end_lng'),
                'length': block.get('length'),
                'depth_m': block.get('depth_m'),
                'stash_path': block.get('stash_path'),
                'cpce_cpc_paths': block.get('cpce_cpc_paths') or [],
                'cpce_cpc_filenames': block.get('cpce_cpc_filenames') or [],
                'cpce_image_paths': block.get('cpce_image_paths') or [],
                'cpce_image_filenames': block.get('cpce_image_filenames') or [],
                'cpce_existing_count': block.get('cpce_existing_count', 0),
            })

        stash = {
            'assessment_id': assessment.id,
            'municipality_id': municipality_id,
            'barangay_id': barangay_id,
            'parsed_date': parsed_date.isoformat() if parsed_date else None,
            'methodology': methodology,
            'is_custom_methodology': is_custom_methodology,
            'methodology_author': methodology_author,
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

        active_blocks = [b for b in preview_blocks if not b.get('remove')]
        overall_summary = _overall_cpce_summary(active_blocks)

        from . import context_processors as _cp
        return render(request, 'contributor/edit_confirm.html', {
            'assessment': assessment,
            'blocks': preview_blocks,
            'dup_warnings': dup_warnings,
            'species_count': species_count,
            'overall_summary': overall_summary,
            'municipality': Municipality.objects.get(id=municipality_id),
            'barangay': Barangay.objects.get(id=barangay_id),
            'methodology': methodology,
            'methodology_choices': Assessment.METHODOLOGY_CHOICES,
            'methodology_display': dict(Assessment.METHODOLOGY_CHOICES).get(methodology, methodology),
            'methodology_author': methodology_author,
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
        'methodology_authors': methodology_author_options(assessment.methodology_author),
        'transects': transects,
        'existing_images': existing_images,
        'thesis_url': thesis_url,
        'contributor_ids': ','.join(contributor_ids),
        'contributor_names': ','.join(contributor_names),
        'blocks': db_blocks,
        'meth_value': 'other' if not known_methods or assessment.methodology not in known_methods else assessment.methodology,
        'meth_other': '' if assessment.methodology in known_methods else assessment.methodology,
        'auth_value': _auth_value(assessment.methodology_author),
        'auth_other': assessment.methodology_author or '',
        'sel_province_id': municipality.province_id,
        'sel_municipality_id': municipality_id,
        'sel_barangay_id': barangay_id,
        'barangay_boundary': _location_boundary_json(assessment.barangay),
    })


def _build_edit_preview(assessment, stash):
    """Parse species for every transect in a stashed edit and run duplicate
    detection. Returns (preview_blocks, dup_warnings, species_count)."""
    def _parse_path(path, transect_number=None, sheet_name=None):
        try:
            parsed = parse_cpce_workbook(path, transect_number, sheet_name=sheet_name or None)
            species = []
            for sp in coral_species(parsed or {}):
                family = CODE_FAMILY.get(sp['code'], 'OTHER CORALS WITH NO SPECIFIC GENUS')
                species.append({
                    'sub_category': sp['name'],
                    'major_category': family,
                    'cover': round(float(sp['percent']), 4),
                    'display_sub_category': Species._sentence_case(sp['name']),
                    'display_major_category': Species._sentence_case(family),
                })
            return species
        except Exception:
            return []

    def _summary_for_path(path, transect_number=None, sheet_name=None):
        try:
            parsed = parse_cpce_workbook(path, transect_number, sheet_name=sheet_name or None)
            if parsed:
                return {'major': parsed.get('major') or [], 'total_points': parsed.get('total_points')}
        except Exception:
            pass
        return {'major': [], 'total_points': None}

    preview_blocks = []
    for sb in stash['blocks']:
        pb = dict(sb)
        if pb['remove']:
            pb['species'] = []
        else:
            path = pb.get('stash_path')
            if not path and pb.get('id'):
                t_obj = Transect.objects.filter(id=pb['id']).first()
                if t_obj:
                    fld = t_obj.excel
                    path = fld.path if (fld and hasattr(fld, 'path')) else None
            pb['summary'] = _summary_for_path(path, pb.get('transect_number'), pb.get('sheet_name')) if (path and os.path.exists(path)) else {'major': [], 'total_points': None}
            species = _parse_path(path, pb.get('transect_number'), pb.get('sheet_name')) if (path and os.path.exists(path)) else []
            pb['species'] = species
        pb['count'] = len(pb.get('species', []))
        pb['cpce_count'] = len(pb.get('cpce_cpc_paths') or []) or pb.get('cpce_existing_count', 0)
        pb['cpce_replaced'] = bool(pb.get('cpce_cpc_paths'))
        pb['cpce_image_count'] = len(pb.get('cpce_image_paths') or [])
        pb['existing_cpce'] = []
        if not pb.get('cpce_cpc_paths') and pb.get('id'):
            t_obj = Transect.objects.filter(id=pb['id']).first()
            if t_obj:
                pb['existing_cpce'] = [
                    {'id': c.id, 'name': c.name or os.path.basename(c.file.name), 'has_image': bool(c.image)}
                    for c in t_obj.cpce_files.all()
                ]
        pb['cpce_names_display'] = list(pb.get('cpce_cpc_filenames') or [x['name'] for x in pb['existing_cpce']])

        # Viewer lists require matching original image + `.cpc`; hidden extras
        # remain uploaded/retained but are not rendered as photo views.
        viewable = []
        replaced_cpc_paths = pb.get('cpce_cpc_paths') or []
        replaced_cpc_names = pb.get('cpce_cpc_filenames') or []
        if replaced_cpc_paths:
            for i, cpc_path in enumerate(replaced_cpc_paths):
                name = replaced_cpc_names[i] if i < len(replaced_cpc_names) else os.path.basename(cpc_path)
                if _find_staged_cpce_image(pb, cpc_path, name):
                    viewable.append({'mode': 'staged', 'idx': i, 'name': name})
        elif pb.get('id'):
            t_obj = Transect.objects.filter(id=pb['id']).first()
            if t_obj:
                for c in t_obj.cpce_files.all():
                    if c.image:
                        viewable.append({'mode': 'saved', 'id': c.id, 'name': c.name or os.path.basename(c.file.name)})
        pb['viewable_cpce_files'] = viewable
        preview_blocks.append(pb)

    dup_warnings = []
    for pb in preview_blocks:
        if pb['remove']:
            continue
        others = [o for o in preview_blocks if o is not pb and not o['remove']]
        if pb.get('species'):
            dup_warnings.extend(check_duplicate_species(
                pb['species'], pb.get('depth', 'shallow'), others,
                barangay_id=stash.get('barangay_id'),
                assessment_id=assessment.id))
    dup_warnings = list(dict.fromkeys(dup_warnings))

    species_count = sum(pb.get('count', 0) for pb in preview_blocks)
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
    assessment.methodology_author = stash.get('methodology_author')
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
    def _to_decimal(val, places='0.00000001'):
        if val is None or val == '':
            return None
        try:
            d = Decimal(str(val))
            return d.quantize(Decimal(places), rounding='ROUND_HALF_UP')
        except Exception:
            return None

    assessment_id_str = str(assessment.id)
    for block in stash['blocks']:
        if block['remove']:
            t = Transect.objects.filter(id=block['id']).first() if block.get('id') else None
            if t:
                fld = t.excel
                if fld:
                    p = fld.path if hasattr(fld, 'path') else None
                    if p and os.path.exists(p):
                        os.remove(p)
                t.delete()
            continue
        depth = block.get('depth') or 'shallow'
        if block.get('id'):
            t = Transect.objects.filter(id=block['id']).first()
            if not t:
                continue
            t.depth = depth
            t.sheet_name = block.get('sheet_name') or None
            t.start_lat = _to_decimal(block.get('start_lat'))
            t.start_lng = _to_decimal(block.get('start_lng'))
            t.end_lat = _to_decimal(block.get('end_lat'))
            t.end_lng = _to_decimal(block.get('end_lng'))
            t.length = _to_decimal(block.get('length'), '0.01')
            t.depth_m = _to_decimal(block.get('depth_m'), '0.01')
            t.save()
        else:
            t = Transect.objects.create(
                assessment=assessment,
                transect_number=block['transect_number'],
                depth=depth,
                sheet_name=block.get('sheet_name') or None,
                start_lat=_to_decimal(block.get('start_lat')),
                start_lng=_to_decimal(block.get('start_lng')),
                end_lat=_to_decimal(block.get('end_lat')),
                end_lng=_to_decimal(block.get('end_lng')),
                length=_to_decimal(block.get('length'), '0.01'),
                depth_m=_to_decimal(block.get('depth_m'), '0.01'),
            )
        src = block.get('stash_path')
        if src and os.path.exists(src):
            dest_dir = os.path.join(settings.MEDIA_ROOT, 'assessments', 'transect_excel', assessment_id_str)
            os.makedirs(dest_dir, exist_ok=True)
            ext = os.path.splitext(src)[1]
            dest = os.path.join(dest_dir, f't{block["transect_number"]}{ext}')
            shutil.copyfile(src, dest)
            rel = os.path.join('assessments', 'transect_excel', assessment_id_str, f't{block["transect_number"]}{ext}')
            t.excel = rel
            t.save()

        # ---- CPCe `.cpc` source files + original images ----
        cpce_paths = block.get('cpce_cpc_paths') or []
        cpce_names = block.get('cpce_cpc_filenames') or []
        cpce_image_paths = block.get('cpce_image_paths') or []
        cpce_image_filenames = block.get('cpce_image_filenames') or []
        cpce_dir = os.path.join(settings.MEDIA_ROOT, 'assessments', 'cpce_cpc', assessment_id_str, f't{t.transect_number}')
        cpce_img_dir = os.path.join(settings.MEDIA_ROOT, 'assessments', 'cpce_images', assessment_id_str, f't{t.transect_number}')

        if cpce_paths:
            # Full set replacement: drop the old files/images first.
            for old in list(t.cpce_files.all()):
                for fld in (old.file, old.image):
                    try:
                        p = fld.path if fld else None
                    except (ValueError, OSError):
                        p = None
                    if p and os.path.exists(p):
                        try:
                            os.remove(p)
                        except OSError:
                            pass
                old.delete()
            os.makedirs(cpce_dir, exist_ok=True)
            image_map = {}
            for img_src, img_name in zip(cpce_image_paths, cpce_image_filenames):
                image_map.setdefault(_cpc_match_key(img_name), (img_src, img_name))
            os.makedirs(cpce_img_dir, exist_ok=True)
            for idx, cpce_src in enumerate(cpce_paths):
                if not os.path.exists(cpce_src):
                    continue
                cpce_dest_name = f'cpce_{idx + 1}.cpc'
                cpce_dest = os.path.join(cpce_dir, cpce_dest_name)
                cpce_name = cpce_names[idx] if idx < len(cpce_names) else cpce_dest_name
                shutil.copy2(cpce_src, cpce_dest)
                keys = {
                    _cpc_match_key(cpce_name),
                    _cpc_match_key(cpce_dest_name),
                    _cpc_match_key(_cpc_referenced_image_name(cpce_src)),
                }
                img_src = next((image_map[k][0] for k in keys if k in image_map), None)
                img_rel = None
                if img_src and os.path.exists(img_src):
                    img_ext = os.path.splitext(img_src)[1].lower()
                    img_dest_name = f'cpce_{idx + 1}{img_ext}'
                    shutil.copy2(img_src, os.path.join(cpce_img_dir, img_dest_name))
                    img_rel = os.path.join('assessments', 'cpce_images', assessment_id_str, f't{t.transect_number}', img_dest_name)
                obj = TransectCPCEFile.objects.create(
                    transect=t,
                    file=os.path.join('assessments', 'cpce_cpc', assessment_id_str, f't{t.transect_number}', cpce_dest_name),
                    name=cpce_name,
                    order=idx + 1,
                )
                if img_rel:
                    obj.image = img_rel
                    obj.save(update_fields=['image'])
        elif cpce_image_paths:
            # Images only: match them to the existing `.cpc` files by filename.
            image_map = {}
            for img_src, img_name in zip(cpce_image_paths, cpce_image_filenames):
                image_map.setdefault(_cpc_match_key(img_name), (img_src, img_name))
            os.makedirs(cpce_img_dir, exist_ok=True)
            for cpce in t.cpce_files.all():
                keys = {
                    _cpc_match_key(cpce.name),
                    _cpc_match_key(os.path.basename(cpce.file.name)),
                }
                try:
                    keys.add(_cpc_match_key(_cpc_referenced_image_name(cpce.file.path)))
                except (OSError, ValueError):
                    pass
                img_src = next((image_map[k][0] for k in keys if k in image_map), None)
                if not img_src or not os.path.exists(img_src):
                    continue
                if cpce.image:
                    old_p = cpce.image.path
                    if old_p and os.path.exists(old_p):
                        try:
                            os.remove(old_p)
                        except OSError:
                            pass
                img_ext = os.path.splitext(img_src)[1].lower()
                img_dest_name = f'cpce_{cpce.order or cpce.id}{img_ext}'
                shutil.copy2(img_src, os.path.join(cpce_img_dir, img_dest_name))
                cpce.image = os.path.join('assessments', 'cpce_images', assessment_id_str, f't{t.transect_number}', img_dest_name)
                cpce.save(update_fields=['image'])

        # Refresh the stored RESULTS SUMMARY CHART after Excel/sheet edits.
        if t.excel:
            try:
                parsed_t = parse_cpce_workbook(t.excel.path, t.transect_number, sheet_name=t.sheet_name)
                if parsed_t:
                    t.summary = {
                        'major': parsed_t['major'],
                        'total_points': parsed_t['total_points'],
                    }
                    t.save(update_fields=['summary'])
            except Exception:
                pass

    # Clear stale species; they are re-parsed at approval time
    TransectSpecies.objects.filter(transect__assessment=assessment).delete()

    if stash.get('is_custom_methodology'):
        CustomMethodology.objects.get_or_create(name=stash['methodology'])
    if stash.get('methodology_author'):
        MethodologyAuthor.objects.get_or_create(name=stash['methodology_author'])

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


def _find_staged_cpce_image(block, cpc_path, cpc_name):
    """Match an original image (staged in `cpce_image_paths`) to a `.cpc`."""
    img_paths = block.get('cpce_image_paths') or []
    img_names = block.get('cpce_image_filenames') or []
    image_map = {}
    for img_src, img_name in zip(img_paths, img_names):
        image_map.setdefault(_cpc_match_key(img_name), img_src)
    keys = {_cpc_match_key(cpc_name)}
    try:
        keys.add(_cpc_match_key(_cpc_referenced_image_name(cpc_path)))
    except (OSError, ValueError):
        pass
    for k in keys:
        if k in image_map:
            return image_map[k]
    return None


def _get_edit_stash_block(request, assessment_id, block_key):
    stash = request.session.get('edit_stash') or {}
    try:
        ok = int(stash.get('assessment_id', 0)) == int(assessment_id)
    except (ValueError, TypeError):
        ok = False
    if not ok:
        raise Http404('Edit preview expired')
    if not Assessment.objects.filter(id=assessment_id, uploaded_by=request.user).exists():
        raise Http404()
    for b in (stash.get('blocks') or []):
        if b.get('key') == block_key:
            return b
    raise Http404('Transect block not found')


@login_required
def edit_cpce_cpc_preview(request, assessment_id, block_key, file_idx):
    """CPCe viewer for a `.cpc` staged in an edit (not yet saved)."""
    block = _get_edit_stash_block(request, assessment_id, block_key)
    cpce_paths = block.get('cpce_cpc_paths') or []
    cpce_names = block.get('cpce_cpc_filenames') or []
    if file_idx < 0 or file_idx >= len(cpce_paths):
        raise Http404('CPCe file not found')
    cpc_path = cpce_paths[file_idx]
    name = cpce_names[file_idx] if file_idx < len(cpce_names) else os.path.basename(cpc_path)
    try:
        with open(cpc_path, 'rb') as fh:
            text = fh.read().decode('utf-8', errors='replace')
    except (OSError, ValueError):
        raise Http404('CPCe file not found')
    data = _parse_cpc_text(text)
    image_url = ''
    if _find_staged_cpce_image(block, cpc_path, name):
        image_url = reverse('edit_cpce_cpc_image', args=[assessment_id, block_key, file_idx])
    return render(request, 'cpce_cpc_viewer.html', {
        'name': name,
        'image_url': image_url,
        'raw_url': reverse('edit_cpce_cpc_raw', args=[assessment_id, block_key, file_idx]),
        'data': data,
    })


@login_required
def edit_cpce_cpc_raw(request, assessment_id, block_key, file_idx):
    block = _get_edit_stash_block(request, assessment_id, block_key)
    cpce_paths = block.get('cpce_cpc_paths') or []
    if file_idx < 0 or file_idx >= len(cpce_paths):
        raise Http404('CPCe file not found')
    try:
        with open(cpce_paths[file_idx], 'rb') as fh:
            data = fh.read()
    except (OSError, ValueError):
        raise Http404('CPCe file not found')
    return HttpResponse(data, content_type='text/plain; charset=utf-8')


@login_required
def edit_cpce_cpc_image(request, assessment_id, block_key, file_idx):
    block = _get_edit_stash_block(request, assessment_id, block_key)
    cpce_paths = block.get('cpce_cpc_paths') or []
    cpce_names = block.get('cpce_cpc_filenames') or []
    if file_idx < 0 or file_idx >= len(cpce_paths):
        raise Http404('CPCe file not found')
    cpc_path = cpce_paths[file_idx]
    name = cpce_names[file_idx] if file_idx < len(cpce_names) else os.path.basename(cpc_path)
    img = _find_staged_cpce_image(block, cpc_path, name)
    if not img or not os.path.exists(img):
        raise Http404('Image not found')
    ext = os.path.splitext(img)[1].lower()
    content_type = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png'}.get(ext, 'image/jpeg')
    return FileResponse(open(img, 'rb'), content_type=content_type)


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
        return redirect(_role_assessment_detail_url_name(request), assessment_id)

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'confirm':
            _finalize_edit_save(request, assessment, stash)
            shutil.rmtree(stash.get('stash_dir', ''), ignore_errors=True)
            request.session.pop('edit_stash', None)
            messages.success(request, 'Assessment has been updated and resubmitted for review.')
            return redirect(_role_assessment_list_url_name(request))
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
        'methodology_author': stash.get('methodology_author'),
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


def _excel_content_errors(f, sheet_name=None):
    """Parse an uploaded CPCe Excel file and return human-readable content errors.

    Mirrors the upload flow so edited/uploaded CPCe Excel files get the same
    format warnings before saving."""
    ext = os.path.splitext(f.name)[1]
    fd, tmp_path = tempfile.mkstemp(suffix=ext)
    try:
        with os.fdopen(fd, 'wb') as tmp:
            for chunk in f.chunks():
                tmp.write(chunk)
        # File is fully closed here so openpyxl can reopen it safely on
        # Windows (reopening an open NamedTemporaryFile raises Errno 13).
        try:
            parsed = parse_cpce_workbook(tmp_path, sheet_name=sheet_name or None)
        except Exception as e:
            return [str(e)]
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
    if parsed and parsed.get('species'):
        return []
    return ['No valid CPCe data found (missing RESULTS SUMMARY CHART or species list).']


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
    barangay_filter = request.GET.get('barangay', '')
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
    if barangay_filter:
        assessments = assessments.filter(barangay__id=barangay_filter)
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
        'barangay_filter': barangay_filter,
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
        'assessment_drafts': _assessment_drafts_for_session(request),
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
            if transect.excel and os.path.exists(transect.excel.path):
                parsed = parse_cpce_workbook(transect.excel.path, transect.transect_number,
                                              sheet_name=transect.sheet_name)
                for s in coral_species(parsed or {}):
                    s['depth'] = 'N/A' if transect.depth == 'na' else transect.get_depth_display()
                    s['depth_key'] = transect.depth
                    s['transect_id'] = transect.id
                    s['transect_number'] = transect.transect_number
                    s['display_sub_category'] = Species._sentence_case(s['name'])
                    s['display_major_category'] = Species._sentence_case(
                        CODE_FAMILY.get(s['code'], 'OTHER CORALS WITH NO SPECIFIC GENUS'))
                    s['cover'] = s['percent']
                    parsed_species.append(s)

    _ensure_transect_summaries(transects)
    transects = list(transects)
    total_length = round(sum(
        float(t.length) for t in transects if t.length is not None), 2)
    return render(request, 'admin/assessments/detail.html', {
        'assessment': assessment,
        'transects': transects,
        'parsed_species': parsed_species,
        'has_species_records': has_species_records,
        'overall_summary': _overall_cpce_summary(transects),
        'total_length': total_length,
        'methodology_authors': methodology_author_options(assessment.methodology_author),
        **_assessment_detail_display(assessment, transects, has_species_records),
        **_assessment_boundary_context(assessment),
    })


def _attach_cpce_review(transects, all_species):
    """Attach per-transect CPCe review data used on the approval screens.

    Parses each stored ``.cpc`` so curators can see point/annotation totals,
    whether the original image was uploaded, and whether the file count and
    point total agree with the Excel summary.
    """
    species_by_transect = {}
    for sp in all_species:
        species_by_transect.setdefault(sp.get('transect'), []).append(sp)

    for t in transects:
        files = list(t.cpce_files.all())
        total_points = 0
        total_annotations = 0
        with_image = 0
        for f in files:
            points, annotations = 0, 0
            try:
                with open(f.file.path, 'rb') as fh:
                    data = _parse_cpc_text(fh.read().decode('utf-8', errors='replace'))
                points = int(data.get('point_count') or 0)
                annotations = len(data.get('annotations') or [])
            except (OSError, ValueError, TypeError):
                pass
            f.viewer_points = points
            f.viewer_annotations = annotations
            total_points += points
            total_annotations += annotations
            if f.image:
                with_image += 1

        excel_total = (t.summary or {}).get('total_points')
        try:
            excel_total = int(excel_total) if excel_total is not None else None
        except (TypeError, ValueError):
            excel_total = None

        # Display only .cpc + matching-original-image pairs. Uploaded `.cpc`
        # without a matching original is still retained/counted, but not shown
        # in the photo+markers viewer. Original images without `.cpc` are not
        # retained for rendering. Nothing is rejected from upload on image count.
        review_files = [f for f in files if f.image]

        t.review_files = review_files
        t.review_species = species_by_transect.get(t.transect_number, [])
        t.cpc_file_count = len(files)
        t.cpc_files_exact = len(files) >= 50
        t.cpc_points_total = total_points
        t.cpc_annotations_total = total_annotations
        t.cpc_images_total = with_image
        t.cpc_excel_total = excel_total
        t.cpc_points_match = (
            excel_total is not None and total_points == excel_total
        )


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
        if transect.excel and os.path.exists(transect.excel.path):
            parsed = parse_cpce_workbook(transect.excel.path, transect.transect_number,
                                              sheet_name=transect.sheet_name)
            if parsed and not transect.summary:
                # Older submissions may not have the summary persisted yet.
                transect.summary = {
                    'major': parsed.get('major') or [],
                    'total_points': parsed.get('total_points'),
                }
            for sp in coral_species(parsed or {}):
                family = CODE_FAMILY.get(sp['code'], 'OTHER CORALS WITH NO SPECIFIC GENUS')
                sp['transect'] = transect.transect_number
                sp['depth'] = transect.get_depth_display()
                sp['sub_category'] = sp['name']
                sp['major_category'] = family
                sp['cover'] = round(float(sp['percent']), 2)
                sp['display_sub_category'] = Species._sentence_case(sp['name'])
                sp['display_major_category'] = Species._sentence_case(family)
                all_species.append(sp)

    _attach_cpce_review(transects, all_species)
    grade_context = _review_grade_context(transects, all_species)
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
        'overall_summary': _overall_cpce_summary(transects),
        'methodology_authors': methodology_author_options(assessment.methodology_author),
        **grade_context,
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

        if action == 'update_author':
            author = (request.POST.get('methodology_author') or '').strip()
            assessment.methodology_author = author or None
            assessment.save(update_fields=['methodology_author'])
            if author:
                MethodologyAuthor.objects.get_or_create(name=author)
            messages.success(request, 'Methodology author saved.')
            log_security_event('assessment_author_updated', request=request,
                               details={'assessment_id': assessment.id,
                                        'methodology_author': author})
            next_url = (request.POST.get('next') or '').strip()
            if next_url.startswith('/') and not next_url.startswith('//'):
                return redirect(next_url)
            if assessment.status == 'submitted':
                return redirect('admin_confirm_approval', assessment_id=assessment.id)
            return redirect('admin_assessment_detail', assessment_id=assessment.id)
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
            messages.success(request, f'Assessment approved. {species_count} tau record(s) created.')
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
            messages.success(request, f'Assessment returned to pending. {deleted} tau record(s) removed.')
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
                start_lat=OuterRef('start_lat'),
                start_lng=OuterRef('start_lng'),
                end_lat=OuterRef('end_lat'),
                end_lng=OuterRef('end_lng'),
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
                'start_lat': request.POST.get('start_lat', ''),
                'start_lng': request.POST.get('start_lng', ''),
                'end_lat': request.POST.get('end_lat', ''),
                'end_lng': request.POST.get('end_lng', ''),
            }
            depth = (request.POST.get('depth') or 'shallow').strip()
            if depth not in ('shallow', 'deep', 'na'):
                depth = 'shallow'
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
                depth=depth,
                start_lat=to_decimal(fields['start_lat']),
                start_lng=to_decimal(fields['start_lng']),
                end_lat=to_decimal(fields['end_lat']),
                end_lng=to_decimal(fields['end_lng']),
                source='manual',
            )
            messages.success(request, f'Reference coordinates added for {barangay.name}.')
            return redirect('admin_barangay_transect_coords', barangay_id=barangay.id)

        elif action == 'edit':
            btc_id = request.POST.get('transect_id')
            btc = get_object_or_404(BarangayTransect, id=btc_id, barangay=barangay)

            fields = {
                'start_lat': request.POST.get('start_lat', ''),
                'start_lng': request.POST.get('start_lng', ''),
                'end_lat': request.POST.get('end_lat', ''),
                'end_lng': request.POST.get('end_lng', ''),
            }
            depth = (request.POST.get('depth') or btc.depth or 'shallow').strip()
            if depth not in ('shallow', 'deep', 'na'):
                depth = 'shallow'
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

            btc.depth = depth
            btc.start_lat = to_decimal(fields['start_lat'])
            btc.start_lng = to_decimal(fields['start_lng'])
            btc.end_lat = to_decimal(fields['end_lat'])
            btc.end_lng = to_decimal(fields['end_lng'])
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
                messages.success(request, f'Reference coordinates deleted from {barangay.name}.')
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
            field_file = transect.excel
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
                start_lat=OuterRef('start_lat'),
                start_lng=OuterRef('start_lng'),
                end_lat=OuterRef('end_lat'),
                end_lng=OuterRef('end_lng'),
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
            'depth': btc.depth,
            'sLat': float(btc.start_lat) if btc.start_lat else None,
            'sLng': float(btc.start_lng) if btc.start_lng else None,
            'eLat': float(btc.end_lat) if btc.end_lat else None,
            'eLng': float(btc.end_lng) if btc.end_lng else None,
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
                'start_lat': request.POST.get('start_lat', ''),
                'start_lng': request.POST.get('start_lng', ''),
                'end_lat': request.POST.get('end_lat', ''),
                'end_lng': request.POST.get('end_lng', ''),
            }
            depth = (request.POST.get('depth') or 'shallow').strip()
            if depth not in ('shallow', 'deep', 'na'):
                depth = 'shallow'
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
                depth=depth,
                start_lat=to_decimal(fields['start_lat']),
                start_lng=to_decimal(fields['start_lng']),
                end_lat=to_decimal(fields['end_lat']),
                end_lng=to_decimal(fields['end_lng']),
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
                'start_lat': request.POST.get('start_lat', ''),
                'start_lng': request.POST.get('start_lng', ''),
                'end_lat': request.POST.get('end_lat', ''),
                'end_lng': request.POST.get('end_lng', ''),
            }
            depth = (request.POST.get('depth') or btc.depth or 'shallow').strip()
            if depth not in ('shallow', 'deep', 'na'):
                depth = 'shallow'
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

            btc.depth = depth
            btc.start_lat = to_decimal(fields['start_lat'])
            btc.start_lng = to_decimal(fields['start_lng'])
            btc.end_lat = to_decimal(fields['end_lat'])
            btc.end_lng = to_decimal(fields['end_lng'])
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
            'depth': t.depth,
            'sLat': float(t.start_lat) if t.start_lat else None,
            'sLng': float(t.start_lng) if t.start_lng else None,
            'eLat': float(t.end_lat) if t.end_lat else None,
            'eLng': float(t.end_lng) if t.end_lng else None,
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
        messages.success(request, f'Family "{name.upper()}" created with initial tau.')
    return redirect('admin_manage_species')


def _family_species_redirect(family_name):
    """Redirect back to a family's tau page (uses ?name=)."""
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
                f'Family renamed to "{new_name}". {updated} tau updated '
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
            messages.error(request, 'Tau name is required.')
            return _family_species_redirect(family_name)
        sub_category = sub_category.strip().upper()
        if Species.objects.filter(sub_category__iexact=sub_category, major_category__iexact=family_name).exists():
            messages.error(request, f'Tau "{sub_category}" already exists in {family_name}.')
            return _family_species_redirect(family_name)
        _clear_species_aliases(sub_category, family_name)
        Species.objects.create(sub_category=sub_category, major_category=family_name.strip().upper(), code=code)
        messages.success(request, f'Tau "{sub_category}" added to {family_name.upper()}.')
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
            messages.error(request, 'Tau name is required.')
            return _family_species_redirect(family_name)
        sub_category = sub_category.strip().upper()
        if Species.objects.filter(sub_category__iexact=sub_category, major_category__iexact=family_name).exclude(id=species_id).exists():
            messages.error(request, f'Tau "{sub_category}" already exists in {family_name}.')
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
            f'Tau updated to "{sub_category}". All assessments using it were updated.'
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
        messages.success(request, f'Tau "{name}" deleted.')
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
            messages.error(request, f'Cannot delete family "{family_name}" — some tau are used in approved assessments.')
            return redirect('admin_manage_species')
        count = species_in_family.count()
        species_in_family.delete()
        messages.success(request, f'Family "{family_name}" and {count} tau deleted.')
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
    barangay_filter = request.GET.get('barangay', '')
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
    if barangay_filter:
        assessments = assessments.filter(barangay__id=barangay_filter)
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
        'barangay_filter': barangay_filter,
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
        'assessment_drafts': _assessment_drafts_for_session(request),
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
            if transect.excel and os.path.exists(transect.excel.path):
                parsed = parse_cpce_workbook(transect.excel.path, transect.transect_number,
                                              sheet_name=transect.sheet_name)
                for s in coral_species(parsed or {}):
                    s['depth'] = 'N/A' if transect.depth == 'na' else transect.get_depth_display()
                    s['depth_key'] = transect.depth
                    s['transect_id'] = transect.id
                    s['transect_number'] = transect.transect_number
                    s['display_sub_category'] = Species._sentence_case(s['name'])
                    s['display_major_category'] = Species._sentence_case(
                        CODE_FAMILY.get(s['code'], 'OTHER CORALS WITH NO SPECIFIC GENUS'))
                    s['cover'] = s['percent']
                    parsed_species.append(s)

    _ensure_transect_summaries(transects)
    transects = list(transects)
    total_length = round(sum(
        float(t.length) for t in transects if t.length is not None), 2)
    return render(request, 'curator/assessment_detail.html', {
        'assessment': assessment,
        'transects': transects,
        'parsed_species': parsed_species,
        'has_species_records': has_species_records,
        'overall_summary': _overall_cpce_summary(transects),
        'total_length': total_length,
        'methodology_authors': methodology_author_options(assessment.methodology_author),
        **_assessment_detail_display(assessment, transects, has_species_records),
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
        if transect.excel and os.path.exists(transect.excel.path):
            parsed = parse_cpce_workbook(transect.excel.path, transect.transect_number,
                                              sheet_name=transect.sheet_name)
            if parsed and not transect.summary:
                # Older submissions may not have the summary persisted yet.
                transect.summary = {
                    'major': parsed.get('major') or [],
                    'total_points': parsed.get('total_points'),
                }
            for sp in coral_species(parsed or {}):
                family = CODE_FAMILY.get(sp['code'], 'OTHER CORALS WITH NO SPECIFIC GENUS')
                sp['transect'] = transect.transect_number
                sp['depth'] = transect.get_depth_display()
                sp['sub_category'] = sp['name']
                sp['major_category'] = family
                sp['cover'] = round(float(sp['percent']), 2)
                sp['display_sub_category'] = Species._sentence_case(sp['name'])
                sp['display_major_category'] = Species._sentence_case(family)
                all_species.append(sp)

    _attach_cpce_review(transects, all_species)
    grade_context = _review_grade_context(transects, all_species)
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
        'overall_summary': _overall_cpce_summary(transects),
        'methodology_authors': methodology_author_options(assessment.methodology_author),
        **grade_context,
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

        if action == 'update_author':
            author = (request.POST.get('methodology_author') or '').strip()
            assessment.methodology_author = author or None
            assessment.save(update_fields=['methodology_author'])
            if author:
                MethodologyAuthor.objects.get_or_create(name=author)
            messages.success(request, 'Methodology author saved.')
            log_security_event('assessment_author_updated', request=request,
                               details={'assessment_id': assessment.id,
                                        'methodology_author': author})
            next_url = (request.POST.get('next') or '').strip()
            if next_url.startswith('/') and not next_url.startswith('//'):
                return redirect(next_url)
            if assessment.status == 'submitted':
                return redirect('curator_confirm_approval', assessment_id=assessment.id)
            return redirect('curator_assessment_detail', assessment_id=assessment.id)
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
            messages.success(request, f'Assessment approved. {species_count} tau record(s) created.')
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
            messages.success(request, f'Assessment returned to pending. {deleted} tau record(s) removed.')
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
    unique_transects = set()
    species_set = set()
    b_species = {}
    excellent = good = fair = poor = 0
    cover_sum = 0.0
    cover_count = 0
    trend_years = {}
    m_ids = set()
    b_ids = set()

    def _health_for_species(species_list):
        if not species_list:
            return {'label': None, 'avg': None, 'category': None, 'category_key': ''}
        avg = sum(float(s.cover) for s in species_list)
        health = hcc_category(avg)          # Licuanan et al. (2020): strict > boundaries
        category_key = health.get('key') or ''
        legacy_label = {'A': 'excellent', 'B': 'good', 'C': 'fair', 'D': 'poor'}.get(category_key)
        return {
            'label': legacy_label,           # preserve existing color mapping / callers
            'avg': round(avg, 1),
            'category': health.get('label'), # display name: Category A/B/C/D
            'category_key': category_key,
            'color': health.get('color'),
        }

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
            unique_transects.add(_transect_uniqueness_key(a, t))
            sp = list(t.species_data.all())
            sp_ids = sorted({int(ts.species_id) for ts in sp})
            for ts in sp:
                species_set.add(ts.species_id)
                b_species.setdefault(b_id, set()).add(ts.species_id)
            transects_list.append({
                'n': t.transect_number,
                'depth': t.depth,
                's': {
                    's': [float(t.start_lat), float(t.start_lng)] if t.start_lat is not None and t.start_lng is not None else None,
                    'e': [float(t.end_lat), float(t.end_lng)] if t.end_lat is not None and t.end_lng is not None else None,
                },
                'sc': len(sp_ids),
                'sp_ids': sp_ids,
                'sh': _health_for_species(sp),
                'sl': float(t.length) if t.length is not None else None,
                'sd': float(t.depth_m) if t.depth_m is not None else None,
                'sheet': t.sheet_name or '',
                'summary': t.summary or None,
            })

        cover = float(a.overall_coral_cover) if a.overall_coral_cover is not None else None

        # Licuanan et al. (2020) grades + overall CPCe chart for this assessment.
        hcc = hcc_category(cover) if cover is not None else None
        diversity = a.diversity
        transect_models = list(a.transects.all())
        overall_cpce = _overall_cpce_summary(transect_models)
        total_transect_length = round(sum(
            float(t.length) for t in transect_models if t.length is not None), 2)

        contributors = []
        for c in a.contributors.all():
            name = c.get_full_name()
            if not name and c.user is not None:
                name = c.user.email
            if name:
                contributors.append(name)

        municipalities[m_id]['barangays'][b_id]['assessments'].append({
            'id': a.id,
            'd': str(a.assessment_date),
            'c': a.condition or '',
            'cc': cover,
            'mt': a.get_methodology_display_name(),
            'ma': (a.methodology_author or '').strip(),
            'up': uploader_name,
            'contrib': contributors,
            'desc': (a.description or '').strip(),
            'notes': (a.notes or '').strip(),
            'approved': a.approved_at.strftime('%Y-%m-%d') if a.approved_at else '',
            'hcc': hcc['key'] if hcc else '',
            'hcc_label': hcc['label'] if hcc else '',
            'dv': diversity['key'],
            'dv_label': diversity['label'],
            'taus': diversity['taus'],
            'ov': overall_cpce,
            'nt': len(transect_models),
            'tl': total_transect_length,
            'has_pdf': bool(a.thesis_pdf),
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
                    # 's' holds the transect's start/end coords: {'s': [...], 'e': [...]}
                    for depth_data in [bt.get('s') or {}]:
                        start = depth_data.get('s')
                        end = depth_data.get('e')
                        if start:
                            all_lats.append(start[0])
                            all_lngs.append(start[1])
                        if end:
                            all_lats.append(end[0])
                            all_lngs.append(end[1])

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
                'spc': len(b_species.get(b_id, ())),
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
            'total_transects': len(unique_transects),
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