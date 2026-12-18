"""The GitLab forge, against canned API answers — no glab, no network."""

import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from prtop import model
from prtop.config import Config
from prtop.forges.gitlab import (
    MUST_PASS_PIPELINE,
    REVIEW_STATUS,
    GitLab,
    project_path_from_summary,
    unresolved_threads_await_user,
)
from prtop.model import ForgeError, short_ids
from prtop.report import ACT, PEOPLE, REVIEW_SIGNAL, RUNNING, open_row
from prtop.tasks import IssueTasks, NoTasks, task_source

HOST = "gitlab.example.com"
PROJECT = "acme/web/frontend"
ENCODED = "acme%2Fweb%2Ffrontend"
KEY = f"{PROJECT}!7"
MR = f"projects/{ENCODED}/merge_requests/7"
MR_DETAIL = f"{MR}?include_diverged_commits_count=true"
ME = "john.doe"
QUERY = "scope=assigned_to_me&state=opened&non_archived=true&per_page=100&page=1"
LIST_ALL = f"merge_requests?{QUERY}"


class FakeGitLab(GitLab):
    """Serves `responses[path]`; a path it was not given fails like an outage."""

    def __init__(self, responses: dict, **settings):
        super().__init__(Config(state_dir=Path("unused"), gitlab_host=HOST, **settings), sleep=self.sleep)
        self.responses = responses
        self.calls: list[str] = []
        self.sleeps: list[float] = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)

    def api(self, path):
        self.calls.append(path)
        if path not in self.responses:
            raise ForgeError(f"no answer for {path}")
        if isinstance(self.responses[path], ForgeError):
            raise self.responses[path]
        return self.responses[path]


def thread(*authors, resolved=False):
    """A resolvable discussion, written by `authors` in order."""
    return {"notes": [
        {"author": {"username": a}, "resolvable": True, "resolved": resolved}
        for a in authors
    ]}


def open_mr(detailed_status="not_approved", **fields):
    return {
        LIST_ALL: [{"iid": 7, "references": {"full": f"{PROJECT}!7"}}],
        MR_DETAIL: {"title": "feat: x", "detailed_merge_status": detailed_status,
             "web_url": f"https://{HOST}/{PROJECT}/-/merge_requests/7", **fields},
        f"{MR}/approvals": {"approved": False, "approvals_required": 1, "approved_by": []},
    }


def job(status, name="deploy_production", id=1):
    return {"name": name, "status": status, "id": id}


class OwnThreads(unittest.TestCase):
    def awaits(self, discussions):
        return unresolved_threads_await_user(discussions, ME)

    def test_a_thread_you_opened_and_nobody_answered_waits_on_no_reply(self):
        self.assertFalse(self.awaits([thread(ME)]))

    def test_a_reviewer_replying_in_your_thread_turns_it_into_feedback(self):
        self.assertTrue(self.awaits([thread(ME, "alice.martin")]))

    def test_a_thread_a_reviewer_opened_waits_on_your_reply(self):
        self.assertTrue(self.awaits([thread("bob.smith")]))

    def test_a_resolved_reviewer_thread_is_behind_you(self):
        self.assertFalse(self.awaits([thread("alice.martin", resolved=True)]))

    def test_one_reviewer_thread_among_your_own_is_enough(self):
        self.assertTrue(self.awaits([thread(ME), thread(ME), thread("carol.white")]))

    def test_a_plain_comment_is_not_a_thread_to_resolve(self):
        comment = {"individual_note": True, "notes": [
            {"author": {"username": "alice.martin"}, "resolvable": False},
        ]}
        self.assertFalse(self.awaits([comment]))

    def test_gitlabs_own_system_notes_never_make_a_thread_await_you(self):
        own = thread(ME)
        own["notes"].append({"author": {"username": "gitlab-bot"}, "system": True, "resolvable": False})
        self.assertFalse(self.awaits([own]))


class OpenMergeRequests(unittest.TestCase):
    def test_without_a_group_the_whole_instance_is_listed(self):
        forge = FakeGitLab({LIST_ALL: []})
        self.assertEqual(forge.open_merge_requests(NoTasks()), {})
        self.assertEqual(forge.calls, [LIST_ALL])

    def test_a_group_limits_the_listing_to_it_and_its_subgroups(self):
        listing = f"groups/acme%2Fweb/merge_requests?{QUERY}"
        forge = FakeGitLab({listing: []}, gitlab_group="acme/web")
        forge.open_merge_requests(NoTasks())
        self.assertEqual(forge.calls, [listing])

    def test_an_mr_is_keyed_by_its_project_and_number_with_its_review_state(self):
        entry = FakeGitLab(open_mr()).open_merge_requests(NoTasks())[KEY]
        self.assertEqual(entry["status"], model.AWAITING_REVIEW)
        self.assertEqual(entry["web_url"], f"https://{HOST}/{PROJECT}/-/merge_requests/7")

    def test_an_mr_in_review_that_fell_behind_its_target_needs_a_rebase(self):
        entry = FakeGitLab(open_mr(diverged_commits_count=1)).open_merge_requests(NoTasks())[KEY]
        self.assertEqual(entry["status"], model.REBASE_NEEDED)

    def test_a_draft_behind_its_target_stays_a_draft(self):
        forge = FakeGitLab(open_mr("draft_status", draft=True, diverged_commits_count=3))
        entry = forge.open_merge_requests(NoTasks())[KEY]
        self.assertEqual(entry["status"], model.DRAFT)

    def test_reviewer_feedback_outranks_a_branch_behind_its_target(self):
        forge = FakeGitLab(open_mr("requested_changes", diverged_commits_count=2))
        entry = forge.open_merge_requests(NoTasks())[KEY]
        self.assertEqual(entry["status"], model.CHANGES_REQUESTED)

    def test_an_mr_short_of_its_approvals_is_unapproved(self):
        entry = FakeGitLab(open_mr()).open_merge_requests(NoTasks())[KEY]
        self.assertEqual((entry["fully_approved"], entry["approval_required"]), (False, True))

    def cell(self, approvals, detailed="mergeable"):
        responses = open_mr(detailed)
        responses[f"{MR}/approvals"] = approvals
        r = open_row("frontend!7", FakeGitLab(responses).open_merge_requests(NoTasks())[KEY])
        return r.mark, r.status

    def test_an_mr_that_got_the_approvals_its_project_requires_reads_approved(self):
        approvals = {"approved": True, "approvals_required": 2, "approved_by": [{"user": {"username": "alice"}}]}
        self.assertEqual(self.cell(approvals), (ACT, "✅ mergeable, approved"))

    def test_an_mr_in_a_project_requiring_no_approval_reads_mergeable_alone(self):
        approvals = {"approved": True, "approvals_required": 0, "approved_by": []}
        self.assertEqual(self.cell(approvals), (ACT, "✅ mergeable"))

    def test_an_approval_given_where_none_is_required_is_not_named_either(self):
        approvals = {"approved": True, "approvals_required": 0, "approved_by": [{"user": {"username": "alice"}}]}
        self.assertEqual(self.cell(approvals, "ci_still_running"), (RUNNING, "⏳ CI running"))

    def test_an_mr_gitlab_calls_unapproved_stays_unapproved_whatever_the_count_says(self):
        approvals = {"approved": False, "approvals_required": 0, "approved_by": []}
        self.assertEqual(self.cell(approvals, "ci_still_running"), (RUNNING, "⏳ CI running, unapproved"))

    def test_an_instance_that_does_not_count_required_approvals_keeps_naming_the_approval(self):
        approvals = {"approved": False, "approved_by": []}
        self.assertEqual(self.cell(approvals), (PEOPLE, "👀 mergeable, unapproved"))

    def test_auto_merge_waiting_on_a_failed_pipeline_gitlab_calls_mergeable_is_on_you(self):
        responses = open_mr("mergeable", merge_when_pipeline_succeeds=True, head_pipeline={"status": "failed"})
        responses[f"{MR}/approvals"] = {"approved": True, "approvals_required": 1, "approved_by": []}
        entry = FakeGitLab(responses).open_merge_requests(NoTasks())[KEY]
        self.assertEqual((entry["status"], entry["auto_merge"]), (model.CI_FAILED, True))

    def test_auto_merge_on_a_mergeable_mr_whose_pipeline_passed_leaves_it_mergeable(self):
        for pipeline in (None, {"status": "success"}, {"status": "skipped"}):
            with self.subTest(pipeline):
                responses = open_mr("mergeable", merge_when_pipeline_succeeds=True, head_pipeline=pipeline)
                self.assertEqual(FakeGitLab(responses).open_merge_requests(NoTasks())[KEY]["status"], model.MERGEABLE)

    TRAIN = f"projects/{ENCODED}/merge_trains/main?scope=active&sort=asc&per_page=100"

    def on_auto_merge(self, train=None, approved=True, auto_merge=True, branch="main"):
        responses = open_mr("ci_still_running", merge_when_pipeline_succeeds=auto_merge, target_branch=branch)
        responses[f"{MR}/approvals"] = {"approved": approved, "approvals_required": 1, "approved_by": []}
        if train is not None:
            responses[self.TRAIN] = train
        return responses

    def test_an_mr_on_its_branchs_merge_train_reads_where_it_sits(self):
        train = [{"merge_request": {"iid": 3}}, {"merge_request": {"iid": 7}}]
        entry = FakeGitLab(self.on_auto_merge(train)).open_merge_requests(NoTasks())[KEY]
        self.assertEqual((entry["status"], entry["merge_train_position"]), (model.MERGE_TRAIN, 2))

    def test_an_mr_set_to_auto_merge_but_off_the_train_keeps_its_state(self):
        entry = FakeGitLab(self.on_auto_merge([{"merge_request": {"iid": 3}}])).open_merge_requests(NoTasks())[KEY]
        self.assertEqual((entry["status"], entry["merge_train_position"]), (model.CI_RUNNING, None))

    def test_a_train_an_instance_or_token_cannot_read_leaves_the_mr_to_read_as_auto_merge(self):
        for code in (404, 403):
            refused = ForgeError(f"glab api failed\nglab: {code} Not Found (HTTP {code})")
            with self.subTest(code):
                entry = FakeGitLab(self.on_auto_merge(refused)).open_merge_requests(NoTasks())[KEY]
                self.assertEqual((entry["status"], entry["auto_merge"]), (model.CI_RUNNING, True))

    def test_a_train_call_the_instance_fails_fails_the_fetch_like_any_other_call(self):
        failed = ForgeError("glab api failed\nglab: 502 Bad Gateway (HTTP 502)")
        with self.assertRaises(ForgeError):
            FakeGitLab(self.on_auto_merge(failed)).open_merge_requests(NoTasks())

    def test_a_train_on_a_branch_with_a_slash_is_asked_for_by_its_encoded_name(self):
        responses = self.on_auto_merge(branch="release/1.0")
        responses[self.TRAIN.replace("/main?", "/release%2F1.0?")] = [{"merge_request": {"iid": 7}}]
        entry = FakeGitLab(responses).open_merge_requests(NoTasks())[KEY]
        self.assertEqual(entry["merge_train_position"], 1)

    def test_an_mr_still_awaiting_approval_is_not_looked_for_on_a_train(self):
        forge = FakeGitLab(self.on_auto_merge(approved=False))
        forge.open_merge_requests(NoTasks())
        self.assertNotIn(self.TRAIN, forge.calls)

    def test_an_approved_mr_not_set_to_auto_merge_is_not_looked_for_on_a_train(self):
        forge = FakeGitLab(self.on_auto_merge(auto_merge=False))
        forge.open_merge_requests(NoTasks())
        self.assertNotIn(self.TRAIN, forge.calls)

    def test_an_mr_set_to_merge_when_its_checks_pass_is_on_auto_merge(self):
        entry = FakeGitLab(open_mr(merge_when_pipeline_succeeds=True)).open_merge_requests(NoTasks())[KEY]
        self.assertTrue(entry["auto_merge"])
        self.assertFalse(FakeGitLab(open_mr()).open_merge_requests(NoTasks())[KEY]["auto_merge"])

    def test_a_merge_status_gitlab_adds_later_passes_through_raw(self):
        entry = FakeGitLab(open_mr("some_status_from_the_future")).open_merge_requests(NoTasks())[KEY]
        self.assertEqual(entry["status"], "some_status_from_the_future")

    def test_every_gitlab_status_maps_to_a_state_the_report_knows(self):
        known = set(REVIEW_SIGNAL) | {model.MERGEABLE}
        self.assertLessEqual(set(REVIEW_STATUS.values()) | set(MUST_PASS_PIPELINE.values()), known)

    def must_pass(self, head_pipeline):
        mr = open_mr("ci_must_pass", head_pipeline=head_pipeline)
        return FakeGitLab(mr).open_merge_requests(NoTasks())[KEY]["status"]

    def test_a_pipeline_that_failed_was_canceled_or_never_ran_is_on_you(self):
        for head_pipeline, status in (
            ({"status": "failed"}, model.CI_FAILED),
            ({"status": "canceled"}, model.CI_CANCELED),
            ({"status": "canceling"}, model.CI_CANCELED),
            (None, model.NO_PIPELINE),
        ):
            with self.subTest(head_pipeline):
                self.assertEqual(self.must_pass(head_pipeline), status)

    def test_a_pipeline_about_to_start_is_on_the_machine(self):
        for pipeline_status in ("created", "scheduled"):
            with self.subTest(pipeline_status):
                self.assertEqual(self.must_pass({"status": pipeline_status}), model.CI_RUNNING)

    def test_a_pipeline_that_must_pass_in_any_other_status_shows_that_status(self):
        self.assertEqual(self.must_pass({"status": "manual"}), "pipeline manual")

    def test_threads_only_you_wrote_in_do_not_await_you(self):
        responses = open_mr("discussions_not_resolved")
        responses[f"{MR}/discussions?per_page=100&page=1"] = [thread(ME)]
        responses["user"] = {"username": ME}
        entry = FakeGitLab(responses).open_merge_requests(NoTasks())[KEY]
        self.assertFalse(entry["threads_await_user"])

    def test_a_configured_username_is_not_asked_of_the_instance(self):
        responses = open_mr("discussions_not_resolved")
        responses[f"{MR}/discussions?per_page=100&page=1"] = [thread(ME)]
        forge = FakeGitLab(responses, gitlab_username=ME)
        forge.open_merge_requests(NoTasks())
        self.assertNotIn("user", forge.calls)

    def test_your_username_is_only_asked_for_when_threads_block_the_merge(self):
        forge = FakeGitLab(open_mr())
        forge.open_merge_requests(NoTasks())
        self.assertNotIn("user", forge.calls)

    def test_an_instance_that_does_not_answer_raises(self):
        with self.assertRaises(ForgeError):
            FakeGitLab({}).open_merge_requests(NoTasks())

    def test_two_projects_of_the_same_name_keep_both_their_rows(self):
        responses = open_mr()
        responses[LIST_ALL] = [
            {"iid": 7, "references": {"full": f"{PROJECT}!7"}},
            {"iid": 7, "references": {"full": "acme/mobile/frontend!7"}},
        ]
        other = "projects/acme%2Fmobile%2Ffrontend/merge_requests/7"
        responses[f"{other}?include_diverged_commits_count=true"] = responses[MR_DETAIL]
        responses[f"{other}/approvals"] = responses[f"{MR}/approvals"]
        keys = FakeGitLab(responses).open_merge_requests(NoTasks())
        self.assertEqual(set(keys), {f"{PROJECT}!7", "acme/mobile/frontend!7"})

    def test_an_mr_whose_project_cannot_be_told_is_skipped(self):
        forge = FakeGitLab({LIST_ALL: [{"iid": 7}]})
        self.assertEqual(forge.open_merge_requests(NoTasks()), {})

    def test_a_reviewer_thread_on_a_later_page_still_awaits_you(self):
        responses = open_mr("discussions_not_resolved")
        responses[f"{MR}/discussions?per_page=100&page=1"] = [thread(ME)] * 100
        responses[f"{MR}/discussions?per_page=100&page=2"] = [thread("alice.martin")]
        entry = FakeGitLab(responses, gitlab_username=ME).open_merge_requests(NoTasks())[KEY]
        self.assertTrue(entry["threads_await_user"])

    def test_more_than_a_hundred_open_mrs_are_all_listed(self):
        mrs = [{"iid": n, "references": {"full": f"acme/repo{n}!{n}"}} for n in range(130)]
        forge = FakeGitLab({LIST_ALL: mrs[:100], LIST_ALL.removesuffix("&page=1") + "&page=2": mrs[100:]})
        forge._hydrate = lambda summary, tasks: (summary["references"]["full"], {})
        self.assertEqual(len(forge.open_merge_requests(NoTasks())), 130)

    def test_discussions_are_read_ten_pages_deep_at_most(self):
        responses = open_mr("discussions_not_resolved")
        for page in range(1, 12):
            responses[f"{MR}/discussions?per_page=100&page={page}"] = [thread(ME)] * 100
        forge = FakeGitLab(responses, gitlab_username=ME)
        forge.open_merge_requests(NoTasks())
        self.assertEqual(sum("/discussions" in call for call in forge.calls), 10)

    def test_every_call_names_the_instance(self):
        forge = GitLab(Config(state_dir=Path("unused"), gitlab_host=HOST))
        with mock.patch("prtop.forges.gitlab.get_json", return_value=[]) as get_json:
            self.assertEqual(forge.api("user"), [])
        self.assertEqual(get_json.call_args.args[0], ["glab", "api", "--hostname", HOST, "user"])

    def test_an_mr_says_which_branch_it_merges_into(self):
        forge = FakeGitLab(open_mr(source_branch="PROJ-9-ui", target_branch="PROJ-9-api"))
        entry = forge.open_merge_requests(NoTasks())[KEY]
        self.assertEqual((entry["source_branch"], entry["target_branch"]), ("PROJ-9-ui", "PROJ-9-api"))


class Tasks(unittest.TestCase):
    def test_an_mr_closing_an_issue_takes_it_as_its_task(self):
        responses = open_mr()
        responses[f"{MR}/closes_issues?per_page=100&page=1"] = [{"iid": 12, "title": "Login fails", "web_url": "https://x.example/12"}]
        entry = FakeGitLab(responses).open_merge_requests(IssueTasks())[KEY]
        self.assertEqual((entry["task"], entry["task_url"]), ("#12 Login fails", "https://x.example/12"))

    def test_an_issue_from_an_external_tracker_goes_by_its_key(self):
        responses = open_mr()
        responses[f"{MR}/closes_issues?per_page=100&page=1"] = [{"id": "PROJ-9", "title": "Login fails"}]
        entry = FakeGitLab(responses).open_merge_requests(IssueTasks())[KEY]
        self.assertEqual(entry["task"], "PROJ-9 Login fails")

    def test_a_branch_based_source_costs_no_issue_call(self):
        forge = FakeGitLab(open_mr(source_branch="PROJ-9-login"))
        entry = forge.open_merge_requests(task_source(Config(state_dir=Path("u"), task_source="jira")))[KEY]
        self.assertEqual(entry["task"], "PROJ-9 login")
        self.assertNotIn(f"{MR}/closes_issues?per_page=100&page=1", forge.calls)


class Merges(unittest.TestCase):
    def merged(self, **fields):
        return {MR: {"state": "merged", "target_branch": "develop", "merge_commit_sha": "abc", **fields}}

    def test_a_merged_mr_is_tracked_through_its_target_branch_pipeline(self):
        responses = self.merged()
        responses[f"projects/{ENCODED}/pipelines?ref=develop&per_page=10"] = [
            {"id": 8, "sha": "zzz"}, {"id": 9, "sha": "abc", "status": "running"},
        ]
        dep = FakeGitLab(responses).merged_deployment(
            {"project_path": PROJECT, "iid": 7, "title": "feat: x", "task": "t", "task_url": "tu", "web_url": "u"}
        )
        self.assertEqual((dep["ref"], dep["pipeline_id"], dep["title"]), ("develop", 9, "feat: x"))
        self.assertEqual((dep["task"], dep["task_url"]), ("t", "tu"))

    def test_an_mr_closed_without_merging_is_not_tracked(self):
        forge = FakeGitLab({MR: {"state": "closed"}})
        self.assertIsNone(forge.merged_deployment({"project_path": PROJECT, "iid": 7}))

    def test_an_entry_that_names_no_mr_is_not_tracked(self):
        self.assertIsNone(FakeGitLab({}).merged_deployment({"title": "x"}))

    def test_when_the_merge_commits_pipeline_never_shows_the_latest_one_stands_in(self):
        responses = self.merged()
        responses[f"projects/{ENCODED}/pipelines?ref=develop&per_page=10"] = [{"id": 8, "sha": "zzz"}]
        responses[f"projects/{ENCODED}/pipelines?ref=develop&per_page=5"] = [{"id": 8, "sha": "zzz"}]
        forge = FakeGitLab(responses)
        self.assertEqual(forge.merged_deployment({"project_path": PROJECT, "iid": 7})["pipeline_id"], 8)
        self.assertEqual(forge.sleeps, [2, 2])

    def test_a_merge_gitlab_names_no_commit_for_goes_to_the_latest_pipeline(self):
        responses = {MR: {"state": "merged"}, f"projects/{ENCODED}/pipelines?ref=main&per_page=5": [{"id": 4}]}
        forge = FakeGitLab(responses)
        self.assertEqual(forge.merged_deployment({"project_path": PROJECT, "iid": 7})["pipeline_id"], 4)
        self.assertEqual(forge.sleeps, [])

    def test_a_branch_without_any_pipeline_has_nothing_to_track(self):
        responses = {MR: {"state": "merged"}, f"projects/{ENCODED}/pipelines?ref=main&per_page=5": []}
        self.assertIsNone(FakeGitLab(responses).merged_deployment({"project_path": PROJECT, "iid": 7}))


class Deployments(unittest.TestCase):
    PIPELINES = f"projects/{ENCODED}/pipelines?ref=main&per_page=20"

    def dep(self, pipeline_id=10):
        return {"project_path": PROJECT, "iid": 7, "ref": "main", "pipeline_id": pipeline_id}

    def test_an_mr_carried_to_production_by_a_later_commit_has_shipped(self):
        forge = FakeGitLab({
            self.PIPELINES: [{"id": 12}],
            f"projects/{ENCODED}/pipelines/12/jobs?per_page=100": [job("success")],
        })
        self.assertEqual(forge.deploy_states({"frontend!7": self.dep(10)})["frontend!7"].kind, model.SHIPPED)

    def test_an_untriggered_production_job_links_to_the_branch_commits_page(self):
        dep = self.dep()
        forge = FakeGitLab({
            self.PIPELINES: [],
            f"projects/{ENCODED}/pipelines/10": {"status": "success"},
            f"projects/{ENCODED}/pipelines/10/jobs?per_page=100": [job("manual", id=77)],
        })
        state = forge.deploy_states({"frontend!7": dep})["frontend!7"]
        self.assertEqual(state.kind, model.AWAITING_TRIGGER)
        self.assertEqual(state.url, f"https://{HOST}/{PROJECT}/-/commits/main?ref_type=HEADS")
        self.assertEqual(dep["prod_job_id"], 77)

    def test_a_failure_dates_from_when_its_pipeline_last_moved(self):
        forge = FakeGitLab({
            self.PIPELINES: [],
            f"projects/{ENCODED}/pipelines/10": {"status": "failed", "updated_at": "2026-12-07T14:12:42.859Z"},
            f"projects/{ENCODED}/pipelines/10/jobs?per_page=100": [job("failed", "test")],
        })
        state = forge.deploy_states({"frontend!7": self.dep()})["frontend!7"]
        self.assertEqual(state.kind, model.PIPELINE_FAILED)
        self.assertEqual(state.since, datetime(2026, 12, 7, 14, 12, 42, 859000, tzinfo=UTC))

    def test_a_pipeline_time_gitlab_writes_oddly_leaves_the_failure_undated(self):
        forge = FakeGitLab({
            self.PIPELINES: [],
            f"projects/{ENCODED}/pipelines/10": {"status": "failed", "updated_at": "2026-12-07 14:12:42 UTC"},
            f"projects/{ENCODED}/pipelines/10/jobs?per_page=100": [job("failed", "test")],
        })
        state = forge.deploy_states({"frontend!7": self.dep()})["frontend!7"]
        self.assertEqual((state.kind, state.since), (model.PIPELINE_FAILED, None))

    def test_a_check_that_gets_no_answer_says_so_on_its_own_row(self):
        state = FakeGitLab({self.PIPELINES: []}).deploy_states({"frontend!7": self.dep()})["frontend!7"]
        self.assertEqual(state.kind, model.CHECK_FAILED)

    def test_the_frontier_looks_past_pipelines_that_did_not_ship(self):
        forge = FakeGitLab({
            self.PIPELINES: [{"id": 9}, {"id": 13}],
            f"projects/{ENCODED}/pipelines/13/jobs?per_page=100": [job("manual")],
            f"projects/{ENCODED}/pipelines/9/jobs?per_page=100": [job("success")],
        })
        self.assertEqual(forge.deploy_states({"frontend!7": self.dep(9)})["frontend!7"].kind, model.SHIPPED)

    def test_its_own_successful_deploy_ships_it_when_no_frontier_is_found(self):
        forge = FakeGitLab({
            self.PIPELINES: [],
            f"projects/{ENCODED}/pipelines/10": {"status": "success"},
            f"projects/{ENCODED}/pipelines/10/jobs?per_page=100": [job("success")],
        })
        self.assertEqual(forge.deploy_states({"frontend!7": self.dep()})["frontend!7"].kind, model.SHIPPED)

    def test_a_pipeline_without_a_production_job_ends_the_tracking(self):
        dep = self.dep()
        forge = FakeGitLab({
            self.PIPELINES: [],
            f"projects/{ENCODED}/pipelines/10": {"status": "success"},
            f"projects/{ENCODED}/pipelines/10/jobs?per_page=100": [job("success", "test")],
        })
        self.assertEqual(forge.deploy_states({"frontend!7": dep})["frontend!7"].kind, model.NO_PROD_JOB)
        self.assertNotIn("prod_job_id", dep)


class MrIds(unittest.TestCase):
    def test_the_table_names_the_mr_by_repo_and_number_alone(self):
        self.assertEqual(short_ids([f"{PROJECT}!1904"]), {f"{PROJECT}!1904": "frontend!1904"})

    def test_the_project_is_read_from_the_mr_reference(self):
        self.assertEqual(project_path_from_summary({"references": {"full": f"{PROJECT}!7"}}), PROJECT)

    def test_the_project_is_read_from_the_mr_url_without_a_reference(self):
        summary = {"web_url": f"https://{HOST}/{PROJECT}/-/merge_requests/7"}
        self.assertEqual(project_path_from_summary(summary), PROJECT)


if __name__ == "__main__":
    unittest.main()
