from django.urls import path, re_path
from django.views.generic.base import RedirectView
from . import views

urlpatterns = [
    # Public URLs
    path('', views.home, name='home'),
    path('about/', views.about, name='about'),
    path('assessment/<int:assessment_id>/', views.public_assessment_detail, name='public_assessment_detail'),
    path('explore/', views.public_dashboard, name='public_dashboard'),
    path('api/public/dashboard-data/', views.public_dashboard_data, name='public_dashboard_data'),
    path('api/public/location-options/', views.public_location_options, name='public_location_options'),
    path('api/public/assessment/<int:assessment_id>/', views.assessment_detail_api, name='assessment_detail_api'),
    path('register/', views.register, name='register'),
    path('login/', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    
    # Dashboard URLs
    path('dashboard/', views.dashboard, name='dashboard'),
    path('admin-dashboard/', views.admin_dashboard, name='admin_dashboard'),
    path('admin-dashboard/map/', views.admin_dashboard_map, name='admin_dashboard_map'),
    path('admin-dashboard/stats/', views.admin_dashboard_stats, name='admin_dashboard_stats'),
    path('curator-dashboard/', views.curator_dashboard, name='curator_dashboard'),
    path('curator-dashboard/map/', views.curator_dashboard_map, name='curator_dashboard_map'),
    path('curator-dashboard/stats/', views.curator_dashboard_stats, name='curator_dashboard_stats'),
    path('contributor-dashboard/', views.contributor_dashboard, name='contributor_dashboard'),
    path('contributor-dashboard/map/', views.contributor_dashboard_map, name='contributor_dashboard_map'),
    path('contributor-dashboard/stats/', views.contributor_dashboard_stats, name='contributor_dashboard_stats'),
    
    # Admin Management URLs
    path('manage/users/', views.admin_manage_users, name='admin_manage_users'),
    path('manage/users/ajax/', views.admin_manage_users_ajax, name='admin_manage_users_ajax'),
    path('manage/users/create/', views.admin_create_user, name='admin_create_user'),
    path('manage/users/edit/<int:user_id>/', views.admin_edit_user, name='admin_edit_user'),
    path('manage/users/action/<int:user_id>/', views.admin_user_action, name='admin_user_action'),
    
    # Curator Management URLs
    path('curator/manage-contributors/', views.curator_manage_contributors, name='curator_manage_contributors'),
    path('curator/manage-contributors/ajax/', views.curator_manage_contributors_ajax, name='curator_manage_contributors_ajax'),
    path('curator/manage-contributors/create/', views.curator_create_contributor, name='curator_create_contributor'),
    path('curator/contributor/action/<int:user_id>/', views.curator_contributor_action, name='curator_contributor_action'),
    path('curator/contributor/edit/<int:user_id>/', views.curator_edit_contributor, name='curator_edit_contributor'),
    
    # ==================== ASSESSMENT URLs ====================
    path('assessment/upload/', views.upload_assessment, name='upload_assessment'),
    path('assessment/cpce-sheets/', views.cpce_sheets, name='cpce_sheets'),
    path('assessment/add-transect/', views.add_transect, name='add_transect'),
    path('assessment/cpce-cpc/<int:pk>/', views.transect_cpce_cpc_view, name='transect_cpce_cpc_view'),
    path('assessment/cpce-cpc/<int:pk>/view/', views.transect_cpce_cpc_preview, name='transect_cpce_cpc_preview'),
    path('assessment/pending-cpce-cpc/<int:transect_idx>/<int:file_idx>/', views.pending_cpce_cpc_view, name='pending_cpce_cpc_view'),
    path('assessment/pending-cpce-cpc/<int:transect_idx>/<int:file_idx>/view/', views.pending_cpce_cpc_preview, name='pending_cpce_cpc_preview'),
    path('assessment/pending-cpce-image/<int:transect_idx>/<int:file_idx>/', views.pending_cpce_image_view, name='pending_cpce_image_view'),
    path('assessment/confirm-duplicate/', views.confirm_duplicate, name='confirm_duplicate'),
    path('assessment/preview/', views.preview_assessment, name='preview_assessment'),
    path('assessment/confirm/', views.confirm_assessment, name='confirm_assessment'),
    path('assessment/my-assessments/', views.my_assessments, name='my_assessments'),
    path('assessment/drafts/<str:draft_id>/delete/', views.delete_assessment_draft, name='delete_assessment_draft'),
    path('assessment/<int:assessment_id>/detail/', views.contributor_assessment_detail, name='contributor_assessment_detail'),
    path('assessment/<int:assessment_id>/edit/', views.edit_assessment, name='edit_assessment'),
    path('assessment/<int:assessment_id>/edit/confirm/', views.edit_confirm, name='edit_confirm'),
    path('assessment/<int:assessment_id>/edit/cpce/<str:block_key>/<int:file_idx>/preview/', views.edit_cpce_cpc_preview, name='edit_cpce_cpc_preview'),
    path('assessment/<int:assessment_id>/edit/cpce/<str:block_key>/<int:file_idx>/raw/', views.edit_cpce_cpc_raw, name='edit_cpce_cpc_raw'),
    path('assessment/<int:assessment_id>/edit/cpce/<str:block_key>/<int:file_idx>/image/', views.edit_cpce_cpc_image, name='edit_cpce_cpc_image'),
    path('assessment/<int:assessment_id>/delete/', views.delete_assessment, name='delete_assessment'),
    path('api/transect-suggestions/', views.get_transect_suggestions, name='transect_suggestions'),
    path('api/check-reference-match/', views.check_reference_match, name='check_reference_match'),
    path('api/species-suggestions/', views.get_species_suggestions, name='species_suggestions'),
    path('api/municipalities/', views.get_municipalities, name='get_municipalities'),
    path('api/barangays/', views.get_barangays, name='get_barangays'),
    path('api/contributors/search/', views.search_contributors, name='search_contributors'),
    path('api/contributors/create/', views.create_contributor, name='create_contributor'),
    path('api/assessments/sync/', views.assessments_sync, name='assessments_sync'),
    path('api/temp-file/<str:tmp_dir_name>/<path:file_path>', views.serve_temp_file, name='serve_temp_file'),
    path('api/temp-file/remove/', views.remove_temp_image, name='remove_temp_image'),
    path('api/notifications/unread-count/', views.notifications_unread_count, name='notifications_unread_count'),
    path('api/notifications/recent/', views.notifications_recent, name='notifications_recent'),
    path('api/notifications/mark-read/', views.notifications_mark_read, name='notifications_mark_read'),

    # ==================== NOTIFICATIONS ====================
    path('notifications/', views.notifications_list, name='notifications_list'),
    path('notifications/mark-all-read/', views.notifications_mark_all_read, name='notifications_mark_all_read'),

    # ==================== ADMIN ASSESSMENT REVIEW ====================
    path('manage/assessments/', views.admin_assessments, name='admin_assessments'),
    path('manage/assessments/ajax/', views.admin_assessments_ajax, name='admin_assessments_ajax'),
    path('manage/assessments/bulk-delete/', views.admin_bulk_delete_assessments, name='admin_bulk_delete_assessments'),
    path('manage/assessments/<int:assessment_id>/', views.admin_assessment_detail, name='admin_assessment_detail'),
    path('manage/assessments/<int:assessment_id>/confirm-approval/', views.admin_confirm_approval, name='admin_confirm_approval'),
    path('manage/assessments/<int:assessment_id>/action/', views.admin_assessment_action, name='admin_assessment_action'),

    # ==================== ADMIN LOCATION MANAGEMENT ====================
    # Province management
    path('manage/locations/',                                                  views.admin_manage_locations,          name='admin_manage_locations'),
    path('manage/locations/add-province/',                                     views.admin_add_province,              name='admin_add_province'),
    path('manage/locations/<int:province_id>/edit/',                           views.admin_edit_province,             name='admin_edit_province'),
    path('manage/locations/<int:province_id>/delete/',                         views.admin_delete_province,           name='admin_delete_province'),
    path('manage/locations/bulk-delete-provinces/',                            views.admin_bulk_delete_provinces,     name='admin_bulk_delete_provinces'),

    # Municipality management (within province)
    path('manage/locations/<int:province_id>/municipalities/',                 views.admin_manage_municipalities,     name='admin_manage_municipalities'),
    path('manage/locations/<int:province_id>/municipalities/add/',             views.admin_add_municipality,         name='admin_add_municipality'),
    path('manage/locations/<int:province_id>/municipalities/bulk-delete/',     views.admin_bulk_delete_municipalities,name='admin_bulk_delete_municipalities'),
    path('manage/locations/municipalities/<int:municipality_id>/edit/',        views.admin_edit_municipality,        name='admin_edit_municipality'),
    path('manage/locations/municipalities/<int:municipality_id>/delete/',      views.admin_delete_municipality,      name='admin_delete_municipality'),
    path('manage/locations/municipalities/<int:municipality_id>/move/',        views.admin_move_municipality,        name='admin_move_municipality'),

    # Barangay management (within municipality)
    path('manage/locations/municipalities/<int:municipality_id>/barangays/',              views.admin_manage_barangays,     name='admin_manage_barangays'),
    path('manage/locations/municipalities/<int:municipality_id>/barangays/bulk-delete/',  views.admin_bulk_delete_barangays,name='admin_bulk_delete_barangays'),
    path('manage/locations/municipalities/<int:municipality_id>/barangays/add/',          views.admin_add_barangay,         name='admin_add_barangay'),
    path('manage/locations/barangays/<int:barangay_id>/edit/',                            views.admin_edit_barangay,        name='admin_edit_barangay'),
    path('manage/locations/barangays/<int:barangay_id>/delete/',                          views.admin_delete_barangay,      name='admin_delete_barangay'),
    path('manage/locations/barangays/<int:barangay_id>/move/',                            views.admin_move_barangay,        name='admin_move_barangay'),

    # Location map view (province / municipality / barangay)
    path('manage/locations/view/<str:loc_type>/<int:loc_id>/', views.admin_location_map, name='admin_location_map'),
    path('manage/locations/boundary/<str:loc_type>/<int:loc_id>/', views.admin_location_boundary, name='admin_location_boundary'),

    # ==================== ADMIN SPECIES MANAGEMENT ====================
    path('manage/coral-life-forms/', views.admin_manage_species, name='admin_manage_species'),
    path('manage/coral-life-forms/add-family/', views.admin_add_family, name='admin_add_family'),
    path('manage/coral-life-forms/family/', views.admin_manage_family_species, name='admin_manage_family_species'),
    path('manage/coral-life-forms/family/<str:family_name>/add/', views.admin_add_species, name='admin_add_species_in_family'),
    path('manage/coral-life-forms/family/<str:family_name>/edit/', views.admin_edit_family, name='admin_edit_family'),
    path('manage/coral-life-forms/<int:species_id>/edit/', views.admin_edit_species, name='admin_edit_species'),
    path('manage/coral-life-forms/<int:species_id>/delete/', views.admin_delete_species, name='admin_delete_species'),
    path('manage/coral-life-forms/family/<str:family_name>/delete/', views.admin_delete_family, name='admin_delete_family'),
    # Redirect old /manage/species/ URLs to the renamed paths
    re_path(r'^manage/species/(?P<rest>.*)$', RedirectView.as_view(
        url='/manage/coral-life-forms/%(rest)s', permanent=True
    )),

    # ==================== ADMIN TRANSECT COORDINATE MANAGEMENT ====================
    path('manage/transect-coords/', views.admin_manage_transect_coords, name='admin_manage_transect_coords'),
    path('manage/transect-coords/<int:barangay_id>/', views.admin_barangay_transect_coords, name='admin_barangay_transect_coords'),

    # ==================== CURATOR ASSESSMENT REVIEW ====================
    path('curator/assessments/', views.curator_assessments, name='curator_assessments'),
    path('curator/assessments/ajax/', views.curator_assessments_ajax, name='curator_assessments_ajax'),
    path('curator/assessments/<int:assessment_id>/', views.curator_assessment_detail, name='curator_assessment_detail'),
    path('curator/assessments/<int:assessment_id>/confirm-approval/', views.curator_confirm_approval, name='curator_confirm_approval'),
    path('curator/assessments/<int:assessment_id>/action/', views.curator_assessment_action, name='curator_assessment_action'),

    # ==================== NEW PROFILE URLs ====================
    path('profile/', views.profile_view, name='profile_view'),
    path('profile/upload-photo/', views.profile_upload_photo, name='profile_upload_photo'),
    path('profile/edit/', views.profile_edit, name='profile_edit'),
    path('profile/change-password/', views.profile_change_password, name='profile_change_password'),
    path('profile/complete-google-profile/', views.complete_google_profile, name='complete_google_profile'),
]