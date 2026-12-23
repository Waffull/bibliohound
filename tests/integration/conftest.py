"""T37: collection releases are never downloaded; a
collection request becomes one request per book. These upstream tests exercise
downloading series packs and collections, which this fork no longer does, so they are
skipped with that reason rather than deleted (upstream keeps them)."""

import pytest

COLLECTION_DOWNLOAD_TESTS = frozenset(
    {
        "tests/integration/test_automatic_acquisition.py::test_automatic_pack_groups_two_requests_and_confirms_both_books",
        "tests/integration/test_automatic_acquisition.py::test_completed_pack_reuse_checks_saved_files_and_recovers_without_new_transfer",
        "tests/integration/test_automatic_acquisition.py::test_incidental_pack_import_preserves_specific_origin_authority",
        "tests/integration/test_automatic_acquisition.py::test_inherited_routes_reach_confirmed_library_through_list_or_series",
        "tests/integration/test_automatic_acquisition.py::test_known_pack_reaches_requested_library_without_importing_unrequested_sibling",
        "tests/integration/test_automatic_acquisition.py::test_later_pack_request_imports_from_completed_transfer_without_republishing",
        "tests/integration/test_automatic_acquisition.py::test_list_addition_completes_reviewed_series_through_one_pack_and_abs",
        "tests/integration/test_automatic_acquisition.py::test_list_series_rechecks_publication_authority_after_download",
        "tests/integration/test_automatic_acquisition.py::test_pack_filename_cannot_override_wrong_downloaded_book_identity",
        "tests/integration/test_automatic_acquisition.py::test_prefer_pack_imports_unrequested_reviewed_child_from_the_same_transfer",
        "tests/integration/test_automatic_acquisition.py::test_reviewed_complete_series_automatically_acquires_and_confirms_each_book",
        "tests/integration/test_automatic_acquisition.py::test_saved_main_book_review_reaches_confirmed_library_after_review_withdrawal",
        "tests/integration/test_automatic_pack_selection.py::test_catalog_pack_prepares_once_with_explicit_corroboration_not_extra_requests",
        "tests/integration/test_automatic_pack_selection.py::test_changed_catalog_before_dispatch_holds_existing_attempt_without_submission",
        "tests/integration/test_automatic_pack_selection.py::test_eligible_pack_is_preferred_to_more_seeded_single_book",
        "tests/integration/test_automatic_pack_selection.py::test_manifest_reranking_uses_target_format_instead_of_sibling_format",
        "tests/integration/test_automatic_packs.py::test_cancel_one_child_preserves_other_and_releases_selection",
        "tests/integration/test_automatic_packs.py::test_independent_automatic_books_share_one_transfer_and_replay",
        "tests/integration/test_automatic_packs.py::test_manual_single_dispatch_cannot_bypass_automatic_budget",
        "tests/integration/test_automatic_packs.py::test_owned_child_is_skipped_while_missing_child_dispatches",
        "tests/integration/test_automatic_packs.py::test_pre_dispatch_revocation_of_child_consent_holds_shared_transfer",
        "tests/integration/test_automatic_packs.py::test_stopped_coordinator_can_release_selection_before_retry",
        "tests/integration/test_automatic_packs.py::test_wait_is_bounded_and_never_invents_second_authorization",
        "tests/integration/test_automatic_packs.py::test_waits_for_other_authorized_assessment_then_groups",
        "tests/integration/test_automatic_packs.py::test_withdrawn_child_does_not_block_surviving_authority",
        "tests/integration/test_download_replacement_import.py::test_reported_imported_pack_reopens_every_members_request",
        "tests/integration/test_download_replacement_import.py::test_wrong_book_inspection_creates_blocklist_and_replacement_command",
        "tests/integration/test_download_reuse.py::test_join_during_live_preflight_is_included_before_submission",
        "tests/integration/test_download_reuse.py::test_later_request_joins_saved_transfer_without_rewriting_receipt",
        "tests/integration/test_download_reuse.py::test_reapproval_cannot_silently_authorize_a_joined_import",
        "tests/integration/test_download_reuse.py::test_reuse_scheduler_reaches_stopped_work_behind_busy_jobs",
        "tests/integration/test_download_reuse.py::test_reuse_verification_expiry_does_not_reset_itself",
        "tests/integration/test_download_reuse.py::test_stopped_reuse_is_visible_and_recheck_is_deduplicated",
        "tests/integration/test_download_reuse.py::test_uncertain_existing_transfer_holds_join_without_new_attempt",
        "tests/integration/test_pack_expansion.py::test_child_uses_saved_pack_observation_without_another_network_job",
        "tests/integration/test_pack_expansion.py::test_extra_children_reject_other_sources_before_resolving_them",
        "tests/integration/test_pack_expansion.py::test_owned_covered_child_is_recorded_without_another_download",
        "tests/integration/test_pack_expansion.py::test_pack_expansion_intersects_review_and_replays_once",
        "tests/integration/test_series_acquisition.py::test_changed_authority_before_dispatch_does_not_borrow_other_consent",
        "tests/integration/test_series_acquisition.py::test_noisy_first_search_is_refined_automatically_before_backoff",
        "tests/integration/test_series_acquisition.py::test_selected_series_books_share_one_eligible_mam_pack_transfer",
        "tests/integration/test_series_acquisition.py::test_series_cancellation_fences_already_prepared_pack_without_submitting",
    }
)
REASON = "T37: collection releases are never downloaded"


def pytest_collection_modifyitems(config, items):
    for item in items:
        if item.nodeid.split("[")[0] in COLLECTION_DOWNLOAD_TESTS:
            item.add_marker(pytest.mark.skip(reason=REASON))
