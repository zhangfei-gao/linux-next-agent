import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from scripts import linux_next_agent as lna


class LinuxNextAgentTests(unittest.TestCase):
    def git(self, repo, *args):
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ).stdout.strip()

    def test_parse_key_values(self):
        self.assertEqual(
            lna.parse_key_values(["platform=nord", "dry_run=true"]),
            {"platform": "nord", "dry_run": "true"},
        )

    def test_parse_bool(self):
        self.assertTrue(lna.parse_bool("yes"))
        self.assertFalse(lna.parse_bool("0"))
        with self.assertRaises(lna.AgentError):
            lna.parse_bool("maybe")

    def test_cli_exposes_update_and_help(self):
        parser = lna.build_parser()
        self.assertEqual(parser.parse_args(["update", "platform=nord"]).command, "update")
        self.assertEqual(parser.parse_args(["help"]).command, "help")
        command = next(action for action in parser._actions if action.dest == "command")
        self.assertEqual(command.choices, ["update", "help"])
        help_text = parser.format_help()
        self.assertIn("examples:", help_text)
        self.assertIn(" --help", help_text)
        self.assertIn("update platform=all build=true", help_text)
        self.assertIn("build_repair_attempts=<n>", help_text)
        self.assertIn("all, hamoa, kaanapali, komali, maili, nord, purwa, talos", help_text)
        self.assertIn("profiles/<platform>.json", help_text)

    def test_paths_and_urls_ignore_environment_overrides(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ,
            {
                "LNA_STATE_ROOT": "/ignored/state",
                "LNA_WORK_ROOT": "/ignored/workspace",
                "LNA_CACHE_ROOT": "/ignored/cache",
                "LNA_REFERENCE_REPO_URL": "https://ignored.example/reference.git",
            },
        ):
            root = Path(tmp)
            paths = lna.build_paths(root)
            self.assertEqual(paths.state, root / "state")
            self.assertEqual(paths.workspace, root / "workspace")
            self.assertEqual(paths.cache, root / "cache")
            self.assertEqual(
                lna.resolve_url({"url": "https://example.com/reference.git"}),
                "https://example.com/reference.git",
            )

    def test_no_reference_platform_profiles(self):
        paths = lna.build_paths(lna.repo_root())
        for platform in [
            "kaanapali",
            "maili",
            "purwa",
            "komali",
            "talos",
            "hamoa",
        ]:
            profile = lna.load_profile(paths, platform)
            self.assertEqual(profile["platform"], platform)
            self.assertTrue(profile["reference"]["optional"])
            self.assertIsNone(lna.resolve_url(profile["reference"]))
            self.assertEqual(
                profile["mailing_lists"][0]["address"],
                "linux-arm-msm@vger.kernel.org",
            )

    def test_configured_platforms_excludes_examples(self):
        paths = lna.build_paths(lna.repo_root())
        self.assertEqual(
            set(lna.configured_platforms(paths)),
            {"kaanapali", "maili", "nord", "talos", "purwa", "hamoa", "komali"},
        )

    def test_update_all_prints_each_platform_build_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = lna.Paths(
                root=root,
                profiles=root / "profiles",
                state=root / "state",
                workspace=root / "workspace",
                cache=root / "cache",
            )

            def update(_paths, args, *, emit, result):
                status = "passed" if args["platform"] == "komali" else "failed"
                verdict = "SYNCED" if status == "passed" else "BUILD_FAILED"
                result.update(
                    {
                        "platform": args["platform"],
                        "run_id": f"run_{args['platform']}",
                        "summary": f"/{args['platform']}/summary.md",
                        "dashboard": f"/{args['platform']}/dashboard.html",
                        "analysis": {"verdict": verdict, "build": {"status": status}},
                    }
                )
                return 0 if status == "passed" else 1

            output = io.StringIO()
            with mock.patch.object(
                lna, "configured_platforms", return_value=["komali", "nord"]
            ), mock.patch.object(lna, "command_update", side_effect=update), redirect_stdout(output):
                returncode = lna.command_update_all(paths, {"platform": "all", "build": "true"})

        self.assertEqual(returncode, 1)
        self.assertIn("finished=komali verdict=SYNCED build=PASSED", output.getvalue())
        self.assertIn(
            "finished=nord verdict=BUILD_FAILED build=FAILED", output.getvalue()
        )
        self.assertIn("verdict=BUILD_FAILED", output.getvalue())

    def test_batch_summary_reports_patch_pending_and_conflict_counts(self):
        records = [{
            "platform": "talos",
            "run_id": "run_talos_test",
            "summary": "/tmp/talos-summary.md",
            "analysis": {
                "verdict": "CONFLICT",
                "new_mail_series": [
                    {"status": "new", "patch_count": 2},
                    {"status": "skipped", "patch_count": 1},
                ],
                "lore": {"lists": [{"candidates": [
                    {"status": "downloaded"},
                    {"status": "deferred"},
                    {"status": "failed"},
                ]}]},
                "replay": [{
                    "applied": [],
                    "replaced": [],
                    "new_series": [],
                    "conflict": {
                        "source": "mail",
                        "needs_resend": True,
                        "subject": "[PATCH 2/2] talos conflict",
                    },
                }],
            },
        }]
        summary = lna.batch_summary_markdown(
            "run_all_test", "2026-12-03T00:00:00+00:00", "CONFLICT", records
        )
        self.assertIn(
            "- talos: CONFLICT, mainline=0, in_next=0, carried=0, new_mail=1 series / 2 patches, pending=2, stale=0, mail_conflicts=1",
            summary,
        )
        self.assertNotIn("|---|", summary)
        self.assertNotIn("[PATCH 2/2] talos conflict", summary)
        dashboard = lna.batch_dashboard_html(
            "run_all_test", "2026-12-03T00:00:00+00:00", "CONFLICT", records
        )
        self.assertIn("Mail conflicts<strong>1</strong>", dashboard)
        self.assertIn("<th>Mail conflicts</th>", dashboard)

    def test_batch_summary_excludes_mixed_stack_mail_conflicts(self):
        record = {
            "platform": "nord",
            "analysis": {
                "verdict": "CONFLICT",
                "replay": [{
                    "applied": [],
                    "replaced": [],
                    "new_series": [],
                    "conflict": {
                        "source": "mail",
                        "needs_resend": False,
                        "subject": "[PATCH] qcom: integration-only conflict",
                    },
                }],
            },
        }

        summary = lna.batch_platform_summary(record)

        self.assertEqual(summary["mail_conflicts"], 0)

    def test_batch_summary_uses_clean_linux_next_mail_preflight(self):
        record = {
            "platform": "maili",
            "analysis": {
                "verdict": "UPDATED",
                "mail_apply_checks": [{
                    "status": "conflict",
                    "patch_subject": "[PATCH v6 3/3] media: qcom: camss: Add support for Hawi",
                    "message_id": "hawi-v6-3@example.com",
                    "files": ["drivers/media/platform/qcom/camss/camss.c"],
                }],
                "replay": [],
            },
        }

        summary = lna.batch_platform_summary(record)

        self.assertEqual(summary["mail_conflicts"], 1)

    def test_batch_summary_excludes_mail_conflict_already_in_linux_next(self):
        message_id = "thermistor-v3@example.com"
        record = {
            "platform": "nord",
            "analysis": {
                "verdict": "UPDATED",
                "upstream": {
                    "patches": [{
                        "status": "in_next",
                        "subject": "arm64: dts: qcom: nord: Add thermistors",
                        "message_ids": [message_id],
                    }],
                },
                "mail_apply_checks": [{
                    "status": "conflict",
                    "patch_subject": "[PATCH v3] arm64: dts: qcom: nord: Add thermistors",
                    "message_id": message_id,
                }],
                "replay": [],
            },
        }

        summary = lna.batch_platform_summary(record)

        self.assertEqual(summary["mail_conflicts"], 0)

    def test_batch_summary_combines_clean_linux_next_and_replay_conflicts(self):
        record = {
            "platform": "maili",
            "analysis": {
                "mail_apply_checks": [{
                    "status": "conflict",
                    "patch_subject": "[PATCH v2] qcom: first conflict",
                    "message_id": "first@example.com",
                }],
                "replay": [{
                    "conflict": {
                        "source": "mail",
                        "needs_resend": True,
                        "subject": "[PATCH v3] qcom: second conflict",
                        "message_id": "second@example.com",
                    },
                }],
            },
        }

        summary = lna.batch_platform_summary(record)

        self.assertEqual(summary["mail_conflicts"], 2)

    def test_identify_stale_series_uses_latest_patch_date(self):
        tracked = [{
            "id": "series1",
            "version": 3,
            "commits": [
                {
                    "subject": "FROMLIST: arm64: qcom: old support",
                    "author_date": "2026-10-01T00:00:00+00:00",
                },
                {
                    "subject": "FROMLIST: arm64: qcom: old dts",
                    "author_date": "2026-10-02T00:00:00+00:00",
                },
            ],
        }]
        stale = lna.identify_stale_series(
            tracked,
            30,
            datetime(2026, 12, 3, tzinfo=timezone.utc),
        )
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["age_days"], 62)
        self.assertEqual(stale[0]["patch_count"], 2)

    def test_drop_message_id_drops_complete_revision_series(self):
        first_id = "20261201-feature-v2-1-abc123@example.com"
        second_id = "20261201-feature-v2-2-abc123@example.com"
        commits = [
            {"sha": "a" * 40, "subject": "FROMLIST: feature core", "message_ids": [first_id]},
            {"sha": "b" * 40, "subject": "FROMLIST: feature dts", "message_ids": [second_id]},
        ]
        tracking = lna.message_id_tracking(first_id)
        stacks = [{
            "commits": commits,
            "statuses": {commit["sha"]: "apply" for commit in commits},
        }]
        tracked = [{
            "series_key": tracking["series_key"],
            "version": 2,
            "message_ids": [first_id, second_id],
            "commits": commits,
        }]
        dropped, retained = lna.apply_drop_message_ids(stacks, tracked, [second_id])
        self.assertEqual(len(dropped), 1)
        self.assertEqual(retained, [])
        self.assertEqual(
            {stacks[0]["statuses"][commit["sha"]] for commit in commits},
            {"dropped"},
        )

    def test_drop_list_accepts_message_ids_and_lore_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "drop.list"
            path.write_text(
                "# old revision\n"
                "<first@example.com>\n"
                "https://lore.kernel.org/r/second@example.com\n",
                encoding="utf-8",
            )
            self.assertEqual(
                lna.load_drop_message_ids(path),
                ["first@example.com", "second@example.com"],
            )

    def test_conflicting_new_series_is_persisted_for_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = lna.Paths(
                root=root,
                profiles=root / "profiles",
                state=root / "state",
                workspace=root / "workspace",
                cache=root / "cache",
            )
            mbox = root / "retry.mbx"
            mbox.write_text("retry\n", encoding="utf-8")
            profile = {
                "platform": "talos",
                "reference": {"optional": True},
            }
            analysis = {
                "verdict": "CONFLICT",
                "persistent_stack": {"ref": "refs/heads/previous"},
                "new_mail_series": [{
                    "status": "new",
                    "subject": "[PATCH v2 0/2] talos support",
                    "thread_id": "talos-v2@example.com",
                    "message_id": "talos-v2@example.com",
                    "version": 2,
                    "patch_count": 2,
                    "mbox": str(mbox),
                }],
            }
            lna.persist_platform_stack_state(paths, profile, analysis)
            state = json.loads(
                (paths.state / "talos.stack.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state["candidate_ref"], "refs/heads/previous")
            self.assertEqual(len(state["pending_series"]), 1)
            self.assertEqual(state["pending_series"][0]["version"], 2)

    def test_mail_downloads_reuse_persistent_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            thread_cache = lna.mail_cache_directory(root, "threads", "thread@example.com")
            thread_cache.mkdir(parents=True)
            (thread_cache / "thread.mbx").write_text("", encoding="utf-8")
            lna.atomic_write_json(thread_cache / ".complete.json", {"complete": True})
            with mock.patch.object(lna.subprocess, "run") as run:
                download = lna.download_lore_thread(
                    "thread@example.com", thread_cache, root / "b4.log"
                )
            run.assert_not_called()
            self.assertTrue(download["cache_hit"])

            prepared_cache = lna.mail_cache_directory(
                root, "prepared", "series@example.com"
            )
            prepared_cache.mkdir(parents=True)
            mbox = prepared_cache / "tracked-series.mbx"
            mbox.write_text(
                "From sender@example.com Thu Jan  1 00:00:00 1970\n"
                "Message-ID: <series@example.com>\n"
                "Subject: [PATCH v2 1/1] arm64: qcom: nord: cached\n"
                "From: Sender <sender@example.com>\n"
                "\n"
                "diff --git a/a b/a\n"
                "--- a/a\n"
                "+++ b/a\n"
                "+nord\n",
                encoding="utf-8",
            )
            lna.atomic_write_json(prepared_cache / ".complete.json", {"complete": True})
            with mock.patch.object(lna.subprocess, "run") as run:
                prepared = lna.prepare_latest_revision(
                    "series@example.com",
                    prepared_cache,
                    "tracked-series",
                    root / "b4.log",
                )
            run.assert_not_called()
            self.assertTrue(prepared["cache_hit"])
            self.assertEqual(prepared["version"], 2)

    def test_latest_next_tag(self):
        self.assertEqual(
            lna.latest_next_tag(["v6.1", "next-20261201", "next-20261203", "foo"]),
            "next-20261203",
        )

    def test_release_cycle_starts_at_latest_rc1(self):
        cycle = lna.select_release_cycle(
            ["v7.2", "v7.3", "v7.4-rc1", "v7.4-rc2", "v7.5-rc1"]
        )
        self.assertEqual(cycle["rc1_tag"], "v7.5-rc1")
        self.assertEqual(cycle["release"], "7.5")
        self.assertEqual(cycle["previous_final"], "v7.3")
        self.assertEqual(cycle["likely_next"], "7.6")

    def test_upstream_status_prioritizes_mainline(self):
        self.assertEqual(lna.upstream_patch_status(True, False, True), "mainline")
        self.assertEqual(lna.upstream_patch_status(True, True, True), "historical")
        self.assertEqual(lna.upstream_patch_status(False, False, True), "in_next")
        self.assertEqual(lna.upstream_patch_status(False, False, False), "carried")

    def test_reference_message_id_already_in_linux_next_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            target = repo / "nord.dtsi"
            target.write_text("first\nlast\n", encoding="utf-8")
            self.git(repo, "add", "nord.dtsi")
            self.git(repo, "commit", "-m", "base")
            base_sha = self.git(repo, "rev-parse", "HEAD")
            self.git(repo, "tag", "v7.3")
            self.git(repo, "branch", "mainline")

            message_id = "nord-stats-v2-1-series@example.com"
            self.git(repo, "switch", "-c", "reference")
            target.write_text("first\nstats\nlast\n", encoding="utf-8")
            self.git(
                repo,
                "commit",
                "-am",
                "FROMLIST: arm64: dts: qcom: nord: Add stats\n\n"
                f"Link: https://lore.kernel.org/r/{message_id}",
            )
            reference_sha = self.git(repo, "rev-parse", "HEAD")

            self.git(repo, "switch", "main")
            target.write_text("first\nlast\nstats\n", encoding="utf-8")
            self.git(
                repo,
                "commit",
                "-am",
                "arm64: dts: qcom: nord: Add stats\n\n"
                f"Link: https://patch.msgid.link/{message_id}",
            )
            next_sha = self.git(repo, "rev-parse", "HEAD")
            self.git(repo, "tag", "next-test")

            statuses = lna.cherry_status(
                repo,
                "refs/tags/next-test",
                "refs/heads/reference",
                base_sha,
            )
            self.assertEqual(statuses[reference_sha], "apply")
            stack = {
                "branch": "reference",
                "reference_ref": "refs/heads/reference",
                "base": {"sha": base_sha},
                "statuses": statuses,
                "commits": [{
                    "sha": reference_sha,
                    "subject": "FROMLIST: arm64: dts: qcom: nord: Add stats",
                    "message_ids": [message_id],
                    "tracking": {
                        "message_id": message_id,
                        "version": 2,
                        "index": 1,
                    },
                    "trailers": {},
                }],
            }
            cycle = {
                "rc1_tag": "v7.4-rc1",
                "release": "7.4",
                "previous_final": "v7.3",
                "likely_next": "7.5",
                "mainline_ref": "refs/heads/mainline",
            }

            result = lna.classify_upstream_patches(
                lna.build_paths(root),
                repo,
                "nord",
                cycle,
                {"tag": "next-test", "sha": next_sha},
                [stack],
            )

        self.assertEqual(stack["statuses"][reference_sha], "upstreamed")
        self.assertEqual(stack["upstream_statuses"][reference_sha], "in_next")
        self.assertEqual(result["counts"]["in_next"], 1)

    def test_message_id_index_is_reused_for_other_platforms(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            target = repo / "patches"
            target.write_text("nord\n", encoding="utf-8")
            self.git(repo, "add", "patches")
            self.git(
                repo,
                "commit",
                "-m",
                "arm64: qcom: add nord\n\n"
                "Link: https://patch.msgid.link/nord@example.com",
            )
            target.write_text("nord\nmaili\n", encoding="utf-8")
            self.git(
                repo,
                "commit",
                "-am",
                "arm64: qcom: add maili\n\n"
                "Link: https://patch.msgid.link/maili@example.com",
            )
            index_root = root / "cache" / "upstream" / "message-ids"

            first = lna.message_commits_in_revision(
                repo,
                "HEAD",
                ["nord@example.com"],
                index_root=index_root,
            )
            with mock.patch.object(lna, "run_git", wraps=lna.run_git) as run_git:
                second = lna.message_commits_in_revision(
                    repo,
                    "HEAD",
                    ["maili@example.com"],
                    index_root=index_root,
                )

        self.assertIn("nord@example.com", first)
        self.assertIn("maili@example.com", second)
        commands = [call.args[0][0] for call in run_git.call_args_list]
        self.assertEqual(commands, ["rev-parse"])

    def test_new_rc1_resets_old_mainline_and_rechecks_pending_patches(self):
        old_state = {
            "cycle": {"rc1_tag": "v7.4-rc1"},
            "patches": [
                {"id": "merged", "source_sha": "a" * 40, "status": "mainline"},
                {
                    "id": "pending",
                    "source_sha": "b" * 40,
                    "status": "in_next",
                    "subject": "pending patch",
                    "trailers": {},
                },
            ],
        }
        cycle = {
            "rc1_tag": "v7.5-rc1",
            "release": "7.5",
            "previous_final": "v7.4",
            "likely_next": "7.6",
            "mainline_ref": "refs/remotes/mainline/master",
        }
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            lna, "load_json", return_value=old_state
        ), mock.patch.object(
            lna, "single_commit_upstreamed", side_effect=[True, False, True]
        ):
            result = lna.classify_upstream_patches(
                lna.build_paths(Path(tmp)),
                Path(tmp),
                "nord",
                cycle,
                {"tag": "next-test", "sha": "c" * 40},
                [],
            )
        self.assertEqual(result["counts"]["mainline"], 1)
        self.assertEqual(len(result["patches"]), 1)
        self.assertEqual(result["patches"][0]["id"], "pending")

    def test_previous_upstream_records_use_batched_message_id_lookup(self):
        message_id = "20261130-nord-stats-v2-1-series@example.com"
        old_state = {
            "cycle": {"rc1_tag": "v7.4-rc1"},
            "patches": [{
                "id": "pending",
                "source_sha": "a" * 40,
                "status": "carried",
                "subject": "arm64: qcom: add stats",
                "author_name": "Patch Author",
                "author_email": "author@example.com",
                "message_ids": [message_id],
                "trailers": {},
            }],
        }
        cycle = {
            "rc1_tag": "v7.4-rc1",
            "release": "7.4",
            "previous_final": "v7.3",
            "likely_next": "7.5",
            "mainline_ref": "refs/remotes/mainline/master",
        }
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            lna, "load_json", return_value=old_state
        ), mock.patch.object(
            lna,
            "message_commits_in_revision",
            return_value={message_id: "b" * 40},
        ) as batch_lookup, mock.patch.object(
            lna, "revision_contains_commit", return_value=False
        ), mock.patch.object(
            lna, "single_commit_upstreamed"
        ) as single_lookup:
            result = lna.classify_upstream_patches(
                lna.build_paths(Path(tmp)),
                Path(tmp),
                "nord",
                cycle,
                {"tag": "next-test", "sha": "c" * 40},
                [],
            )

        batch_lookup.assert_called_once()
        single_lookup.assert_not_called()
        self.assertEqual(result["patches"][0]["status"], "in_next")

    def test_upstream_state_backfills_missing_author_from_source_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Patch Author")
            self.git(repo, "config", "user.email", "author@example.com")
            (repo / "README").write_text("patch\n", encoding="utf-8")
            self.git(repo, "add", "README")
            self.git(repo, "commit", "-m", "arm64: qcom: add device")
            sha = self.git(repo, "rev-parse", "HEAD")
            old_state = {
                "cycle": {"rc1_tag": "v7.4-rc1"},
                "patches": [{
                    "id": "pending",
                    "source_sha": sha,
                    "status": "in_next",
                    "subject": "arm64: qcom: add device",
                    "trailers": {},
                }],
            }
            cycle = {
                "rc1_tag": "v7.4-rc1",
                "release": "7.4",
                "previous_final": "v7.3",
                "likely_next": "7.5",
                "mainline_ref": "refs/remotes/mainline/master",
            }
            with mock.patch.object(
                lna, "load_json", return_value=old_state
            ), mock.patch.object(
                lna, "single_commit_upstreamed", return_value=False
            ):
                result = lna.classify_upstream_patches(
                    lna.build_paths(Path(tmp)),
                    repo,
                    "nord",
                    cycle,
                    {"tag": "next-test", "sha": "c" * 40},
                    [],
                )
        self.assertEqual(result["patches"][0]["author_name"], "Patch Author")
        self.assertEqual(result["patches"][0]["author_email"], "author@example.com")

    def test_message_id_tracking_and_subject_normalization(self):
        self.assertEqual(
            lna.message_id_from_text(
                "https://patch.msgid.link/20260922-maili_camcc-v4-2-series@example.com"
            ),
            "20260922-maili_camcc-v4-2-series@example.com",
        )
        self.assertEqual(
            lna.message_id_tracking(
                "20261130-nord_stats-v3-2-2ed355718ad7@oss.qualcomm.com"
            ),
            {
                "message_id": "20261130-nord_stats-v3-2-2ed355718ad7@oss.qualcomm.com",
                "series_key": "20261130-nord_stats|2ed355718ad7@oss.qualcomm.com",
                "version": 3,
                "index": 2,
            },
        )
        self.assertEqual(
            lna.normalize_patch_subject("FROMLIST: arm64: qcom: Add Nord"),
            "arm64: qcom: add nord",
        )
        self.assertEqual(
            lna.normalize_patch_subject("[PATCH v4 1/2] arm64: qcom: Add Nord"),
            "arm64: qcom: add nord",
        )
        self.assertEqual(
            lna.display_patch_subject("FROMLIST: arm64: qcom: Add Nord"),
            "arm64: qcom: Add Nord",
        )

    def test_relevance_terms_use_word_boundaries(self):
        self.assertTrue(lna.relevance_term_matches("nord", "Add Nord support"))
        self.assertTrue(lna.relevance_term_matches("qcom,nord", "qcom,nord-gcc"))
        self.assertFalse(lna.relevance_term_matches("nord", "unordered packet"))

    def test_reference_tracking_prioritizes_patch_link_over_closes(self):
        body = """iommu: update reserved regions

Closes: https://lore.kernel.org/all/discussion@example.com/
Link: https://lore.kernel.org/r/series-v8-2-patch@example.com
"""
        self.assertEqual(
            lna.reference_commit_message_ids(body),
            ["series-v8-2-patch@example.com", "discussion@example.com"],
        )

    def test_upstream_records_deduplicate_replayed_mail_and_reference_commits(self):
        records = lna.dedupe_upstream_records([
            {
                "id": "patch-id-a",
                "patch_id": "patch-id-a",
                "source_sha": "a" * 40,
                "subject": "media: iris: Add support to select core",
                "branch": "candidate",
                "version": 12,
                "message_ids": ["iris-v12-6@example.com"],
                "trailers": {"Reviewed-by": ["A <a@example.com>"]},
                "status": "carried",
                "last_checked": "2026-12-08T00:00:00+00:00",
            },
            {
                "id": "patch-id-b",
                "patch_id": "patch-id-b",
                "source_sha": "b" * 40,
                "subject": "media: iris: Add support to select core",
                "branch": "candidate",
                "version": 12,
                "message_ids": ["iris-v12-6@example.com"],
                "trailers": {"Reviewed-by": ["B <b@example.com>"]},
                "status": "carried",
                "last_checked": "2026-12-08T00:00:01+00:00",
            },
            {
                "id": "patch-id-c",
                "patch_id": "patch-id-c",
                "source_sha": "c" * 40,
                "subject": "media: iris: Convert AR50LT to per-block power domain data",
                "branch": "early/hwe/nord-next",
                "version": None,
                "message_ids": [],
                "trailers": {},
                "status": "carried",
                "last_checked": "2026-12-08T00:00:00+00:00",
            },
            {
                "id": "patch-id-d",
                "patch_id": "patch-id-d",
                "source_sha": "d" * 40,
                "subject": "media: iris: Convert AR50LT to per-block power domain data",
                "branch": "candidate",
                "version": None,
                "message_ids": [],
                "trailers": {},
                "status": "carried",
                "last_checked": "2026-12-08T00:00:01+00:00",
            },
        ])

        by_subject = {record["subject"]: record for record in records}
        self.assertEqual(len(records), 2)
        self.assertEqual(
            by_subject["media: iris: Add support to select core"]["message_ids"],
            ["iris-v12-6@example.com"],
        )
        self.assertEqual(
            by_subject["media: iris: Add support to select core"]["trailers"][
                "Reviewed-by"
            ],
            ["A <a@example.com>", "B <b@example.com>"],
        )
        self.assertEqual(
            by_subject[
                "media: iris: Convert AR50LT to per-block power domain data"
            ]["source_sha"],
            "d" * 40,
        )

    def test_upstream_records_rekey_persisted_ids_by_message_id(self):
        records = lna.dedupe_upstream_records([
            {
                "id": "old-patch-id-a",
                "patch_id": "old-patch-id-a",
                "source_sha": "a" * 40,
                "subject": "media: iris: Old subject spelling",
                "branch": "candidate",
                "version": 12,
                "message_ids": ["same-patch@example.com"],
                "trailers": {},
                "status": "carried",
                "last_checked": "2026-12-08T00:00:00+00:00",
            },
            {
                "id": "old-patch-id-b",
                "patch_id": "old-patch-id-b",
                "source_sha": "b" * 40,
                "subject": "media: iris: Updated subject spelling",
                "branch": "linux-next",
                "version": 12,
                "message_ids": ["same-patch@example.com"],
                "trailers": {},
                "status": "in_next",
                "last_checked": "2026-12-08T00:00:01+00:00",
            },
        ])

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "in_next")
        self.assertNotIn(records[0]["id"], {"old-patch-id-a", "old-patch-id-b"})

    def test_upstream_records_keep_distinct_message_ids_with_same_subject(self):
        records = lna.dedupe_upstream_records([
            {
                "id": "patch-v1",
                "patch_id": "patch-v1",
                "source_sha": "a" * 40,
                "subject": "media: iris: Same subject",
                "branch": "candidate",
                "version": 1,
                "message_ids": ["patch-v1@example.com"],
                "trailers": {},
                "status": "carried",
                "last_checked": "2026-12-08T00:00:00+00:00",
            },
            {
                "id": "patch-v2",
                "patch_id": "patch-v2",
                "source_sha": "b" * 40,
                "subject": "media: iris: Same subject",
                "branch": "candidate",
                "version": 2,
                "message_ids": ["patch-v2@example.com"],
                "trailers": {},
                "status": "carried",
                "last_checked": "2026-12-08T00:00:01+00:00",
            },
        ])

        self.assertEqual(len(records), 2)

    def test_refresh_upstream_removes_superseded_candidate_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Patch Author")
            self.git(repo, "config", "user.email", "author@example.com")
            (repo / "README").write_text("base\n", encoding="utf-8")
            self.git(repo, "add", "README")
            self.git(repo, "commit", "-m", "base")
            base = self.git(repo, "rev-parse", "HEAD")
            (repo / "README").write_text("v7\n", encoding="utf-8")
            self.git(repo, "commit", "-am", """FROMLIST: arm64: dts: qcom: nord: add CoreSight debug nodes

Link: https://lore.kernel.org/r/20261211-coresight-v7-3-series@example.com
""")
            upstream = {
                "patches": [
                    {
                        "id": "old-v6",
                        "patch_id": "old-v6",
                        "source_sha": "a" * 40,
                        "subject": "arm64: dts: qcom: nord: add CoreSight debug nodes",
                        "author_name": "Patch Author",
                        "author_email": "author@example.com",
                        "branch": "candidate",
                        "version": 6,
                        "message_ids": ["20261210-coresight-v6-3-series@example.com"],
                        "trailers": {},
                        "status": "carried",
                        "last_checked": "2026-12-10T00:00:00+00:00",
                    },
                    {
                        "id": "already-upstream",
                        "patch_id": "already-upstream",
                        "source_sha": "b" * 40,
                        "subject": "arm64: dts: qcom: nord: older upstream patch",
                        "author_name": "Patch Author",
                        "author_email": "author@example.com",
                        "branch": "candidate",
                        "version": 1,
                        "message_ids": ["already-upstream@example.com"],
                        "trailers": {},
                        "status": "in_next",
                        "last_checked": "2026-12-10T00:00:00+00:00",
                    },
                ],
            }

            lna.refresh_upstream_from_candidate(
                upstream,
                repo,
                base,
                set(),
                root / "mail",
            )

        coresight = [
            record
            for record in upstream["patches"]
            if record["subject"]
            == "arm64: dts: qcom: nord: add CoreSight debug nodes"
        ]
        self.assertEqual(len(coresight), 1)
        self.assertEqual(coresight[0]["version"], 7)
        self.assertEqual(coresight[0]["branch"], "candidate")
        self.assertTrue(
            any(record["status"] == "in_next" for record in upstream["patches"])
        )

    def test_refresh_upstream_replaces_forward_ported_reference_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Patch Author")
            self.git(repo, "config", "user.email", "author@example.com")
            (repo / "old.dtsi").write_text("base\n", encoding="utf-8")
            (repo / "new.dtsi").write_text("base\n", encoding="utf-8")
            self.git(repo, "add", "old.dtsi", "new.dtsi")
            self.git(repo, "commit", "-m", "base")
            base = self.git(repo, "rev-parse", "HEAD")
            (repo / "new.dtsi").write_text("base\nforward port\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "PENDING: arm64: qcom: add mappings")
            candidate_sha = self.git(repo, "rev-parse", "HEAD")
            reference_sha = "a" * 40
            upstream = {
                "patches": [{
                    "id": "reference-patch-id",
                    "patch_id": "reference-patch-id",
                    "source_sha": reference_sha,
                    "subject": "arm64: qcom: add mappings",
                    "author_name": "Patch Author",
                    "author_email": "author@example.com",
                    "branch": "early/hwe/nord-next",
                    "version": None,
                    "message_ids": [],
                    "trailers": {},
                    "status": "carried",
                    "last_checked": "2026-12-10T00:00:00+00:00",
                }],
            }

            lna.refresh_upstream_from_candidate(
                upstream,
                repo,
                base,
                {reference_sha},
                root / "mail",
            )

        matching = [
            record
            for record in upstream["patches"]
            if record["subject"] == "arm64: qcom: add mappings"
        ]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["source_sha"], candidate_sha)
        self.assertEqual(matching[0]["branch"], "candidate")

    def test_refresh_upstream_prefers_patch_link_over_closes_message_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Patch Author")
            self.git(repo, "config", "user.email", "author@example.com")
            (repo / "README").write_text("base\n", encoding="utf-8")
            self.git(repo, "add", "README")
            self.git(repo, "commit", "-m", "base")
            base = self.git(repo, "rev-parse", "HEAD")
            (repo / "README").write_text("fixed\n", encoding="utf-8")
            self.git(repo, "commit", "-am", """FROMLIST: media: iris: Fix unbind

Closes: https://lore.kernel.org/all/bug-report@example.com
Link: https://lore.kernel.org/r/iris-fix-v3-3-series@example.com
""")
            candidate_sha = self.git(repo, "rev-parse", "HEAD")
            upstream = {
                "patches": [{
                    "id": lna.upstream_record_id({
                        "message_ids": ["iris-fix-v3-3-series@example.com"]
                    }),
                    "patch_id": "reference-patch-id",
                    "source_sha": "a" * 40,
                    "subject": "media: iris: Fix unbind",
                    "author_name": "Patch Author",
                    "author_email": "author@example.com",
                    "branch": "early/hwe/nord-next",
                    "version": 3,
                    "message_ids": [
                        "iris-fix-v3-3-series@example.com",
                        "bug-report@example.com",
                    ],
                    "trailers": {},
                    "status": "carried",
                    "last_checked": "2026-12-10T00:00:00+00:00",
                }],
            }

            lna.refresh_upstream_from_candidate(
                upstream,
                repo,
                base,
                set(),
                root / "mail",
            )

        matching = [
            record
            for record in upstream["patches"]
            if record["subject"] == "media: iris: Fix unbind"
        ]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["source_sha"], candidate_sha)
        self.assertEqual(matching[0]["branch"], "candidate")
        self.assertEqual(
            matching[0]["message_ids"][0],
            "iris-fix-v3-3-series@example.com",
        )

    def test_upstream_records_merge_reference_and_candidate_by_patch_id(self):
        patch_id = "same-stable-patch-id"
        records = lna.dedupe_upstream_records([
            {
                "id": patch_id,
                "patch_id": patch_id,
                "source_sha": "a" * 40,
                "subject": "arm64: qcom: Add ADSP mappings",
                "branch": "early/hwe/nord-next",
                "version": None,
                "message_ids": [],
                "trailers": {},
                "status": "carried",
                "last_checked": "2026-12-08T00:00:00+00:00",
            },
            {
                "id": "candidate-message-id",
                "patch_id": patch_id,
                "source_sha": "b" * 40,
                "subject": "arm64: qcom: Add ADSP mappings",
                "branch": "candidate",
                "version": 2,
                "message_ids": ["adsp-v2-2@example.com"],
                "trailers": {},
                "status": "carried",
                "last_checked": "2026-12-08T00:00:01+00:00",
            },
        ])

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["branch"], "candidate")
        self.assertEqual(records[0]["version"], 2)
        self.assertEqual(records[0]["message_ids"], ["adsp-v2-2@example.com"])

    def test_upstream_records_prefer_historical_without_message_id(self):
        common = {
            "patch_id": None,
            "subject": "soc: qcom: Internal workaround",
            "branch": "candidate",
            "version": None,
            "message_ids": [],
            "trailers": {},
        }
        records = lna.dedupe_upstream_records([
            {
                **common,
                "id": "carried-id",
                "source_sha": "a" * 40,
                "status": "carried",
                "last_checked": "2026-12-08T00:00:00+00:00",
            },
            {
                **common,
                "id": "historical-id",
                "source_sha": "b" * 40,
                "status": "historical",
                "last_checked": "2026-12-08T00:00:01+00:00",
            },
        ])

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "historical")

    def test_mainline_release_discovers_platform_commits_without_reference(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            self.git(source, "init", "-b", "main")
            self.git(source, "config", "user.name", "Test User")
            self.git(source, "config", "user.email", "test@example.com")
            (source / "README").write_text("base\n", encoding="utf-8")
            self.git(source, "add", "README")
            self.git(source, "commit", "-m", "base")
            self.git(source, "tag", "v7.3")
            (source / "README").write_text("unordered fix\n", encoding="utf-8")
            self.git(source, "commit", "-am", "net: fix unordered delivery")
            (source / "nord").write_text("platform\n", encoding="utf-8")
            self.git(source, "add", "nord")
            self.git(source, "commit", "-m", "arm64: qcom: Add Nord support")
            self.git(source, "tag", "next-test")
            cycle = {
                "rc1_tag": "v7.4-rc1",
                "release": "7.4",
                "previous_final": "v7.3",
                "likely_next": "7.5",
                "mainline_ref": "HEAD",
            }
            result = lna.classify_upstream_patches(
                lna.build_paths(root),
                source,
                "nord",
                cycle,
                {"tag": "next-test", "sha": "c" * 40},
                [],
                profile={"platform": "nord", "aliases": ["nord"]},
            )
        self.assertEqual(result["counts"]["mainline"], 1)
        self.assertEqual(result["patches"][0]["subject"], "arm64: qcom: Add Nord support")

    def test_linux_next_discovers_platform_commits_without_reference(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            (repo / "README").write_text("base\n", encoding="utf-8")
            self.git(repo, "add", "README")
            self.git(repo, "commit", "-m", "base")
            self.git(repo, "tag", "v7.3")
            self.git(repo, "branch", "mainline")
            (repo / "nord").write_text("next\n", encoding="utf-8")
            self.git(repo, "add", "nord")
            self.git(
                repo,
                "commit",
                "-m",
                "arm64: qcom: Add Nord support\n\n"
                "Link: https://patch.msgid.link/nord-v2-1-series@example.com",
            )
            self.git(repo, "tag", "next-test")
            cycle = {
                "rc1_tag": "v7.4-rc1",
                "release": "7.4",
                "previous_final": "v7.3",
                "likely_next": "7.5",
                "mainline_ref": "refs/heads/mainline",
            }
            result = lna.classify_upstream_patches(
                lna.build_paths(root),
                repo,
                "nord",
                cycle,
                {"tag": "next-test", "sha": self.git(repo, "rev-parse", "next-test")},
                [],
                profile={"platform": "nord", "aliases": ["nord"]},
            )
        self.assertEqual(result["counts"]["in_next"], 1)
        self.assertEqual(result["patches"][0]["version"], 2)

    def test_new_mail_series_already_in_linux_next_is_not_reapplied(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            message_id = "nord-v2-1-series@example.com"
            (repo / "nord").write_text("next\n", encoding="utf-8")
            self.git(repo, "add", "nord")
            self.git(
                repo,
                "commit",
                "-m",
                "arm64: qcom: Add Nord support\n\n"
                f"Link: https://patch.msgid.link/{message_id}",
            )
            plans = [{
                "status": "new",
                "message_ids": [message_id],
                "subject": "[PATCH v2] arm64: qcom: Add Nord support",
            }]
            result = lna.classify_new_series_against_base(repo, "HEAD", plans)
        self.assertEqual(result[0]["status"], "upstreamed")
        self.assertEqual(len(result[0]["upstream_shas"]), 1)

    def test_cached_mail_subject_overrides_unversioned_message_id(self):
        message_id = "20261130100228.3121617-1-author@example.com"
        subject = "ASoC: qcom: audioreach: support multichannel PCM formats"
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "mail" / "threads" / "thread"
            cache.mkdir(parents=True)
            (cache / "series").write_text(
                "From sender@example.com Thu Jan  1 00:00:00 1970\n"
                f"Message-ID: <{message_id}>\n"
                f"Subject: [PATCH v6] {subject}\n"
                "From: Sender <sender@example.com>\n"
                "\n"
                "patch body\n",
                encoding="utf-8",
            )
            version_index = lna.cached_patch_version_index(Path(tmp) / "mail")
        tracking = lna.message_id_tracking(message_id)
        self.assertEqual(tracking["version"], 1)
        self.assertEqual(version_index["indices"][message_id], 1)
        self.assertEqual(
            lna.resolved_patch_version(
                [message_id], f"FROMLIST: {subject}", tracking, version_index
            ),
            6,
        )
        self.assertEqual(
            lna.reference_patch_version([message_id], tracking, {
                "message_ids": {},
                "subjects": {lna.normalize_patch_subject(subject): 6},
            }),
            1,
        )

    def test_cached_mail_reply_trailers_are_attached_to_exact_patch(self):
        patch_id = "patch-v1-1-series@example.com"
        reply_id = "review@example.com"
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "mail" / "threads" / "thread"
            cache.mkdir(parents=True)
            (cache / "series").write_text(
                "From sender@example.com Thu Jan  1 00:00:00 1970\n"
                f"Message-ID: <{patch_id}>\n"
                "Subject: [PATCH 1/2] arm64: qcom: first\n"
                "From: Sender <sender@example.com>\n"
                "\n"
                "Signed-off-by: Sender <sender@example.com>\n"
                "\n"
                "From reviewer@example.com Thu Jan  1 00:00:00 1970\n"
                f"Message-ID: <{reply_id}>\n"
                f"In-Reply-To: <{patch_id}>\n"
                "Subject: Re: [PATCH 1/2] arm64: qcom: first\n"
                "From: Reviewer <reviewer@example.com>\n"
                "\n"
                "Reviewed-by: Reviewer <reviewer@example.com>\n"
                "Tested-by: Tester <tester@example.com>\n"
                "\n"
                "From cover-review@example.com Thu Jan  1 00:00:00 1970\n"
                "Message-ID: <cover-review@example.com>\n"
                "In-Reply-To: <cover@example.com>\n"
                "Subject: Re: [PATCH 0/2] arm64: qcom: series\n"
                "From: Cover Reviewer <cover@example.com>\n"
                "\n"
                "Reviewed-by: Cover Reviewer <cover@example.com>\n",
                encoding="utf-8",
            )
            index = lna.cached_patch_trailer_index(Path(tmp) / "mail")
        trailers = lna.resolved_review_trailers(
            [patch_id],
            "arm64: qcom: first",
            {"Reviewed-by": [], "Tested-by": [], "Acked-by": []},
            index,
        )
        self.assertEqual(
            trailers["Reviewed-by"], ["Reviewer <reviewer@example.com>"]
        )
        self.assertEqual(trailers["Tested-by"], ["Tester <tester@example.com>"])
        self.assertNotIn(
            "Cover Reviewer <cover@example.com>", trailers["Reviewed-by"]
        )

    def test_platform_dashboard_shows_patch_author(self):
        run = {
            "platform": "nord",
            "created_at": "2026-12-04T00:00:00+00:00",
            "analysis": {
                "upstream": {
                    "cycle": {"release": "7.4", "likely_next": "7.5"},
                    "counts": {"carried": 1},
                    "reviewed": {},
                    "patches": [
                        {
                            "subject": "arm64: qcom: Add device",
                            "author_name": "Example Author",
                            "author_email": "author@example.com",
                            "status": "carried",
                            "trailers": {
                                "Reviewed-by": [
                                    "Example Reviewer <reviewer@example.com>"
                                ],
                                "Tested-by": [],
                                "Acked-by": ["Example Acker <acker@example.com>"],
                            },
                            "source_sha": "a" * 40,
                        }
                    ],
                },
                "replay": [{
                    "resolved_conflicts": [{
                        "source": "mail",
                        "needs_resend": True,
                        "resolved": True,
                        "resolution": "git-rerere",
                        "subject": "[PATCH v2] arm64: qcom: Add display",
                        "message_id": "display-v2@example.com",
                        "files": ["arch/arm64/qcom/display.dts"],
                    }],
                    "conflict": {
                        "source": "mail",
                        "needs_resend": True,
                        "subject": "[PATCH v3 1/4] arm64: qcom: Add USB",
                        "message_id": "usb-v3-1@example.com",
                        "files": ["arch/arm64/qcom/device.dts"],
                    }
                }],
            },
        }
        dashboard = lna.platform_dashboard_html(run)
        self.assertIn("<th>Author</th>", dashboard)
        self.assertIn("Example Author", dashboard)
        self.assertIn("author@example.com", dashboard)
        self.assertIn("<summary>Reviewed 1, Acked 1</summary>", dashboard)
        self.assertIn("Example Reviewer &lt;reviewer@example.com&gt;", dashboard)
        self.assertIn("Example Acker &lt;acker@example.com&gt;", dashboard)
        self.assertIn("Conflicts<strong>2</strong>", dashboard)
        self.assertIn("Reference failures<strong>0</strong>", dashboard)
        self.assertIn("usb-v3-1@example.com", dashboard)
        self.assertIn("<th>Status</th>", dashboard)
        self.assertEqual(dashboard.count(">Conflict</td>"), 2)
        self.assertNotIn("Resolved by", dashboard)
        self.assertNotIn("git-rerere", dashboard)
        self.assertIn("display-v2@example.com", dashboard)

    def test_platform_dashboard_does_not_flag_mixed_stack_mail_conflict(self):
        run = {
            "platform": "nord",
            "created_at": "2026-12-08T00:00:00+00:00",
            "analysis": {
                "upstream": {"cycle": {}, "counts": {}, "reviewed": {}, "patches": []},
                "replay": [{
                    "resolved_conflicts": [{
                        "source": "mail",
                        "needs_resend": False,
                        "resolved": True,
                        "subject": "[PATCH] qcom: mixed stack resolution",
                        "message_id": "mixed@example.com",
                        "files": ["drivers/example.c"],
                    }],
                    "conflict": None,
                }],
            },
        }

        dashboard = lna.platform_dashboard_html(run)

        self.assertIn("Conflicts<strong>0</strong>", dashboard)
        self.assertIn("Reference failures<strong>0</strong>", dashboard)
        self.assertIn("Mailing list", dashboard)
        self.assertIn(">Resolved</td>", dashboard)
        self.assertNotIn(">Conflict</td>", dashboard)

    def test_platform_dashboard_reports_resolved_reference_conflicts_as_resolutions(self):
        run = {
            "platform": "nord",
            "created_at": "2026-12-11T00:00:00+00:00",
            "analysis": {
                "upstream": {"cycle": {}, "counts": {}, "reviewed": {}, "patches": []},
                "replay": [{
                    "resolved_conflicts": [{
                        "source": "reference",
                        "needs_resend": False,
                        "resolved": True,
                        "resolution": "git-rerere",
                        "subject": "FIXUP: arm64: qcom: update nord",
                        "files": ["arch/arm64/boot/dts/qcom/nord.dtsi"],
                    }],
                    "conflict": None,
                }],
            },
        }

        dashboard = lna.platform_dashboard_html(run)

        self.assertIn("Reference resolutions<strong>1</strong>", dashboard)
        self.assertNotIn("Reference failures<strong>1</strong>", dashboard)
        self.assertIn(">Resolved</td>", dashboard)

    def test_platform_dashboard_flags_clean_linux_next_mail_preflight(self):
        run = {
            "platform": "maili",
            "created_at": "2026-12-08T00:00:00+00:00",
            "analysis": {
                "upstream": {"cycle": {}, "counts": {}, "reviewed": {}, "patches": []},
                "mail_apply_checks": [{
                    "status": "conflict",
                    "patch_subject": "[PATCH v6 3/3] media: qcom: camss: Add support for Hawi",
                    "message_id": "hawi-v6-3@example.com",
                    "files": ["drivers/media/platform/qcom/camss/camss.c"],
                    "error": "CONFLICT (content)",
                }],
                "replay": [],
            },
        }

        dashboard = lna.platform_dashboard_html(run)

        self.assertIn("Conflicts<strong>1</strong>", dashboard)
        self.assertIn("hawi-v6-3@example.com", dashboard)
        self.assertIn("drivers/media/platform/qcom/camss/camss.c", dashboard)
        self.assertIn(">Conflict</td>", dashboard)

    def test_platform_dashboard_excludes_conflict_already_in_linux_next(self):
        message_id = "20261111040021.3636059-2-shengchao.guo@oss.qualcomm.com"
        run = {
            "platform": "nord",
            "created_at": "2026-12-10T00:00:00+00:00",
            "analysis": {
                "upstream": {
                    "cycle": {},
                    "counts": {},
                    "reviewed": {},
                    "patches": [{
                        "status": "in_next",
                        "subject": (
                            "arm64: dts: qcom: nord-ride-embedded: "
                            "Add PMIC ADC thermistor channels"
                        ),
                        "message_ids": [message_id],
                    }],
                },
                "mail_apply_checks": [{
                    "status": "conflict",
                    "patch_subject": (
                        "[PATCH v3] arm64: dts: qcom: nord-ride-embedded: "
                        "Add PMIC ADC thermistor channels"
                    ),
                    "message_id": message_id,
                    "files": ["arch/arm64/boot/dts/qcom/nord-ride-embedded.dts"],
                }],
                "replay": [],
            },
        }

        dashboard = lna.platform_dashboard_html(run)

        self.assertIn("Conflicts<strong>0</strong>", dashboard)
        self.assertNotIn(message_id, dashboard)
        self.assertNotIn(">Conflict</td>", dashboard)

    def test_platform_dashboard_deduplicates_conflict_by_message_id(self):
        run = {
            "platform": "maili",
            "created_at": "2026-12-08T00:00:00+00:00",
            "analysis": {
                "upstream": {"cycle": {}, "counts": {}, "reviewed": {}, "patches": []},
                "mail_apply_checks": [{
                    "status": "conflict",
                    "patch_subject": "[PATCH v6 3/3] qcom: Add Hawi support",
                    "message_id": "<hawi-v6-3@example.com>",
                }],
                "replay": [{
                    "resolved_conflicts": [{
                        "source": "mail",
                        "needs_resend": True,
                        "resolved": True,
                        "subject": "FROMLIST: qcom: Add Hawi support",
                        "message_id": "hawi-v6-3@example.com",
                    }],
                }],
            },
        }

        dashboard = lna.platform_dashboard_html(run)

        self.assertIn("Conflicts<strong>1</strong>", dashboard)
        self.assertEqual(dashboard.count("hawi-v6-3@example.com"), 1)

    def test_conflict_files_are_extracted_from_git_output(self):
        error = (
            "CONFLICT (content): Merge conflict in drivers/example.c\n"
            "CONFLICT (content): Merge conflict in arch/arm64/example.dts\n"
        )
        self.assertEqual(
            lna.conflict_files_from_error(error),
            ["arch/arm64/example.dts", "drivers/example.c"],
        )

    def test_patch_paths_are_extracted_when_three_way_has_no_conflict_stage(self):
        patch = (
            "diff --git a/arch/arm64/boot/dts/qcom/nord.dtsi "
            "b/arch/arm64/boot/dts/qcom/nord.dtsi\n"
            "diff --git a/drivers/usb/example.c b/drivers/usb/example.c\n"
        )
        self.assertEqual(
            lna.patch_paths_from_diff(patch),
            [
                "arch/arm64/boot/dts/qcom/nord.dtsi",
                "drivers/usb/example.c",
            ],
        )

    def test_external_resolver_handles_mail_conflict_and_git_am_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            conflict_file = repo / "conflict.txt"
            conflict_file.write_text("value = base\n", encoding="utf-8")
            self.git(repo, "add", "conflict.txt")
            self.git(repo, "commit", "-m", "base")
            base = self.git(repo, "rev-parse", "HEAD")

            conflict_file.write_text("value = mail\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "qcom: mail change")
            mbox = root / "mail.mbx"
            mbox.write_bytes(
                subprocess.run(
                    ["git", "format-patch", "--stdout", "-1", "HEAD"],
                    cwd=repo,
                    check=True,
                    stdout=subprocess.PIPE,
                ).stdout
            )

            self.git(repo, "reset", "--hard", base)
            conflict_file.write_text("value = linux-next\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "linux-next change")
            linux_next_sha = self.git(repo, "rev-parse", "HEAD")

            fake_resolver = root / "resolver"
            fake_resolver.write_text(
                "#!/bin/sh\n"
                "printf 'value = resolved by AI\\n' > conflict.txt\n",
                encoding="utf-8",
            )
            fake_resolver.chmod(0o755)
            result = lna.apply_prepared_series(
                repo,
                mbox,
                resolver={"command": [str(fake_resolver)], "timeout_seconds": 30},
            )

            self.assertEqual(result["status"], "complete")
            self.assertEqual(conflict_file.read_text(encoding="utf-8"), "value = resolved by AI\n")
            self.assertEqual(len(result["resolved_conflicts"]), 1)
            resolution = result["resolved_conflicts"][0]
            self.assertEqual(resolution["resolution"], "external-resolver")
            self.assertTrue(resolution["resolved"])
            self.assertTrue(resolution["needs_resend"])
            self.assertEqual(self.git(repo, "status", "--short"), "")

            self.git(repo, "reset", "--hard", linux_next_sha)
            with mock.patch.object(lna.shutil, "which", return_value=None):
                cached = lna.apply_prepared_series(repo, mbox)
            self.assertEqual(cached["status"], "complete")
            self.assertEqual(
                cached["resolved_conflicts"][0]["resolution"],
                "resolver-cache",
            )
            self.assertEqual(
                conflict_file.read_text(encoding="utf-8"),
                "value = resolved by AI\n",
            )

    def test_external_resolver_is_disabled_without_ai_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            target = repo / "conflict.txt"
            target.write_text("<<<<<<< HEAD\nbase\n=======\npatch\n>>>>>>> patch\n")
            self.git(repo, "add", "conflict.txt")

            result = lna.resolve_conflict_with_external(
                repo,
                "qcom: conflict",
                ["conflict.txt"],
                "cherry-pick",
            )

            self.assertEqual(result["status"], "disabled")

    def test_external_resolver_skips_reference_patch_already_in_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            target = repo / "feature.c"
            target.write_text("old\n", encoding="utf-8")
            self.git(repo, "add", "feature.c")
            self.git(repo, "commit", "-m", "base")
            base = self.git(repo, "rev-parse", "HEAD")

            target.write_text("new\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "FROMLIST: feature")
            reference_sha = self.git(repo, "rev-parse", "HEAD")

            self.git(repo, "reset", "--hard", base)
            target.write_text("new\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "equivalent candidate change")
            candidate_sha = self.git(repo, "rev-parse", "HEAD")

            fake_resolver = root / "resolver"
            fake_resolver.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_resolver.chmod(0o755)
            result = lna.replay_reference_stack(
                repo,
                {
                    "branch": "early/hwe/nord-next",
                    "commits": [{
                        "sha": reference_sha,
                        "subject": "FROMLIST: feature",
                        "classification": "FROMLIST",
                    }],
                },
                {reference_sha: "apply"},
                resolver={"command": [str(fake_resolver)], "timeout_seconds": 30},
            )

            self.assertEqual(result["status"], "complete")
            self.assertEqual(self.git(repo, "rev-parse", "HEAD"), candidate_sha)
            self.assertEqual(len(result["applied"]), 0)
            self.assertEqual(len(result["upstreamed"]), 1)
            self.assertEqual(
                result["resolved_conflicts"][0]["resolution"],
                "external-resolver-already-applied",
            )
            self.assertEqual(self.git(repo, "status", "--short"), "")

    def test_external_resolver_forward_ports_patch_to_moved_tracked_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            legacy = repo / "legacy.h"
            current = repo / "current.h"
            legacy.write_text("#define OLD_ID 1\n", encoding="utf-8")
            current.write_text("/* current IDs */\n", encoding="utf-8")
            self.git(repo, "add", "legacy.h", "current.h")
            self.git(repo, "commit", "-m", "base")
            base = self.git(repo, "rev-parse", "HEAD")

            legacy.write_text(
                "#define OLD_ID 2\n#define NEW_ID 3\n",
                encoding="utf-8",
            )
            self.git(repo, "commit", "-am", "qcom: update IDs")
            mbox = root / "mail.mbx"
            mbox.write_bytes(
                subprocess.run(
                    ["git", "format-patch", "--stdout", "-1", "HEAD"],
                    cwd=repo,
                    check=True,
                    stdout=subprocess.PIPE,
                ).stdout
            )

            self.git(repo, "reset", "--hard", base)
            legacy.write_text("/* IDs moved */\n", encoding="utf-8")
            current.write_text("#define OLD_ID 1\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "linux-next moves IDs")

            fake_resolver = root / "resolver"
            fake_resolver.write_text(
                "#!/bin/sh\n"
                "printf '/* IDs moved */\\n' > legacy.h\n"
                "printf '#define OLD_ID 2\\n#define NEW_ID 3\\n' > current.h\n",
                encoding="utf-8",
            )
            fake_resolver.chmod(0o755)
            result = lna.apply_prepared_series(
                repo,
                mbox,
                resolver={"command": [str(fake_resolver)], "timeout_seconds": 30},
            )

            self.assertEqual(result["status"], "complete")
            self.assertEqual(
                current.read_text(encoding="utf-8"),
                "#define OLD_ID 2\n#define NEW_ID 3\n",
            )
            self.assertEqual(
                result["resolved_conflicts"][0]["files"],
                ["current.h", "legacy.h"],
            )
            self.assertEqual(self.git(repo, "status", "--short"), "")

    def test_empty_external_resolution_must_be_proven_already_applied(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            target = repo / "feature.c"
            target.write_text("value = base\n", encoding="utf-8")
            self.git(repo, "add", "feature.c")
            self.git(repo, "commit", "-m", "base")
            base = self.git(repo, "rev-parse", "HEAD")

            target.write_text("value = mail\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "qcom: mail change")
            mbox = root / "mail.mbx"
            mbox.write_bytes(
                subprocess.run(
                    ["git", "format-patch", "--stdout", "-1", "HEAD"],
                    cwd=repo,
                    check=True,
                    stdout=subprocess.PIPE,
                ).stdout
            )

            self.git(repo, "reset", "--hard", base)
            target.write_text("value = linux-next\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "linux-next change")

            fake_resolver = root / "resolver"
            fake_resolver.write_text(
                "#!/bin/sh\nprintf 'value = linux-next\\n' > feature.c\n",
                encoding="utf-8",
            )
            fake_resolver.chmod(0o755)
            result = lna.apply_prepared_series(
                repo,
                mbox,
                resolver={"command": [str(fake_resolver)], "timeout_seconds": 30},
            )

            self.assertEqual(result["status"], "conflict")
            self.assertIn(
                "cannot prove that the patch is already applied",
                result["conflict"]["ai_resolution"]["error"],
            )

    def test_mail_apply_check_uses_clean_linux_next_and_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            target = repo / "feature.c"
            target.write_text("value = base\n", encoding="utf-8")
            self.git(repo, "add", "feature.c")
            self.git(repo, "commit", "-m", "base")
            base = self.git(repo, "rev-parse", "HEAD")

            target.write_text("value = mail\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "qcom: mail change")
            mbox = root / "mail.mbx"
            mbox.write_bytes(
                subprocess.run(
                    ["git", "format-patch", "--stdout", "-1", "HEAD"],
                    cwd=repo,
                    check=True,
                    stdout=subprocess.PIPE,
                ).stdout
            )

            self.git(repo, "reset", "--hard", base)
            clean_plan = {"id": "clean", "title": "clean", "mbox": str(mbox)}
            clean = lna.check_mail_plans_against_linux_next(
                repo, base, [clean_plan], root / "cache"
            )
            self.assertEqual(clean[0]["status"], "clean")
            self.assertFalse(clean[0]["cache_hit"])
            self.assertEqual(self.git(repo, "rev-parse", "HEAD"), base)
            self.assertEqual(self.git(repo, "status", "--short"), "")

            cached_mbox = root / "current-run-mail.mbx"
            shutil.copyfile(mbox, cached_mbox)
            cached_plan = {
                "id": "cached",
                "title": "cached",
                "mbox": str(cached_mbox),
            }
            cached = lna.check_mail_plans_against_linux_next(
                repo, base, [cached_plan], root / "cache"
            )
            self.assertEqual(cached[0]["status"], "clean")
            self.assertTrue(cached[0]["cache_hit"])
            self.assertEqual(cached[0]["mbox"], str(cached_mbox))

            target.write_text("value = linux-next\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "linux-next change")
            next_sha = self.git(repo, "rev-parse", "HEAD")
            conflict_plan = {
                "id": "conflict",
                "title": "conflict",
                "mbox": str(mbox),
            }
            conflict = lna.check_mail_plans_against_linux_next(
                repo, next_sha, [conflict_plan], root / "cache"
            )
            self.assertEqual(conflict[0]["status"], "conflict")
            self.assertIn("qcom: mail change", conflict[0]["patch_subject"])
            self.assertEqual(conflict[0]["files"], ["feature.c"])
            self.assertEqual(self.git(repo, "rev-parse", "HEAD"), next_sha)
            self.assertEqual(self.git(repo, "status", "--short"), "")

    def test_plan_tracked_revision_upgrade_requires_complete_lineage(self):
        commits = [
            {
                "sha": "a" * 40,
                "classification": "FROMLIST",
                "tracking": {"index": 1, "message_id": "old-v1-1-x@example.com"},
            },
            {
                "sha": "b" * 40,
                "classification": "FROMLIST",
                "tracking": {"index": 2, "message_id": "old-v1-2-x@example.com"},
            },
        ]
        series = [{
            "id": "series1",
            "branch": "early/hwe/nord-next",
            "version": 1,
            "message_ids": [item["tracking"]["message_id"] for item in commits],
            "commits": commits,
            "normalized_subjects": ["qcom: first", "qcom: second"],
            "complete": True,
        }]
        stacks = [{
            "branch": "early/hwe/nord-next",
            "statuses": {item["sha"]: "apply" for item in commits},
        }]
        lore = {"lists": [{"observed_patches": [{
            "subject": "[PATCH v2 1/2] qcom: first",
            "message_id": "new@example.com",
        }]}]}
        prepared = {
            "path": "/tmp/new.mbx",
            "version": 2,
            "patches": [
                {"message_id": "new-1@example.com", "index": 1},
                {"message_id": "new-2@example.com", "index": 2},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            lna, "prepare_latest_revision", return_value=prepared
        ):
            result = lna.plan_tracked_revision_upgrades(
                series, stacks, lore, Path(tmp)
            )
        self.assertEqual(result[0]["status"], "upgrade")
        self.assertEqual(result[0]["old_version"], 1)
        self.assertEqual(result[0]["new_version"], 2)

    def test_tracked_revision_upgrade_uses_cached_expanded_series(self):
        old_message_id = "20261113-nord-change-v1-1-old@example.com"
        new_message_id = "20261203-nord-change-v2-1-new@example.com"
        subject = "arm64: dts: qcom: nord: add el2 overlay"
        series = [{
            "id": "expanded",
            "branch": "early/hwe/nord-next",
            "version": 1,
            "message_ids": [old_message_id],
            "commits": [{
                "sha": "a" * 40,
                "subject": "FROMLIST: arm64: dts: qcom: nord: Add EL2 overlay",
                "normalized_subject": subject,
                "classification": "FROMLIST",
                "tracking": {"index": 1, "message_id": old_message_id},
            }],
            "normalized_subjects": [subject],
            "complete": True,
        }]
        stacks = [{
            "branch": "early/hwe/nord-next",
            "statuses": {"a" * 40: "apply"},
        }]
        prepared = {
            "path": "/tmp/new.mbx",
            "version": 2,
            "patches": [
                {
                    "message_id": new_message_id,
                    "index": 1,
                    "normalized_subject": subject,
                },
                {
                    "message_id": "20261203-nord-change-v2-2-new@example.com",
                    "index": 2,
                    "normalized_subject": (
                        "arm64: dts: qcom: nord: add adsp mappings"
                    ),
                },
            ],
        }
        cached_index = {
            "message_ids": {},
            "subjects": {subject: 2},
            "subject_message_ids": {subject: new_message_id},
            "indices": {},
            "totals": {},
        }
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            lna, "cached_patch_version_index", return_value=cached_index
        ), mock.patch.object(
            lna, "prepare_latest_revision", return_value=prepared
        ) as prepare:
            result = lna.plan_tracked_revision_upgrades(
                series, stacks, {"lists": []}, Path(tmp)
            )

        self.assertEqual(result[0]["status"], "upgrade")
        self.assertEqual(result[0]["new_version"], 2)
        self.assertEqual(result[0]["selected_indices"], [1, 2])
        self.assertEqual(result[0]["new_message_ids"], [
            new_message_id,
            "20261203-nord-change-v2-2-new@example.com",
        ])
        self.assertEqual(prepare.call_args.args[0], new_message_id)
        self.assertTrue(prepare.call_args.kwargs["refresh"])

    def test_tracked_revision_upgrade_accepts_removed_patch(self):
        subjects = [
            "iommu: first",
            "iommu: second",
            "iommu: removed",
            "iommu: fourth",
            "iommu: fifth",
        ]
        commits = [
            {
                "sha": str(index) * 40,
                "subject": f"FROMLIST: {subject}",
                "normalized_subject": subject,
                "classification": "FROMLIST",
                "tracking": {
                    "index": index,
                    "message_id": f"old-v7-{index}@example.com",
                },
            }
            for index, subject in enumerate(subjects, 1)
        ]
        series = [{
            "id": "contracted",
            "branch": "early/hwe/nord-next",
            "version": 7,
            "message_ids": [item["tracking"]["message_id"] for item in commits],
            "commits": commits,
            "normalized_subjects": subjects,
            "complete": True,
        }]
        stacks = [{
            "branch": "early/hwe/nord-next",
            "statuses": {item["sha"]: "apply" for item in commits},
        }]
        retained_subjects = [subject for subject in subjects if subject != "iommu: removed"]
        prepared = {
            "path": "/tmp/v8.mbx",
            "version": 8,
            "patches": [
                {
                    "message_id": f"new-v8-{index}@example.com",
                    "index": index,
                    "normalized_subject": subject,
                }
                for index, subject in enumerate(retained_subjects, 1)
            ],
        }
        cached_index = {
            "message_ids": {},
            "subjects": {subjects[0]: 8},
            "subject_message_ids": {subjects[0]: "new-v8-1@example.com"},
            "indices": {},
            "totals": {},
        }
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            lna, "cached_patch_version_index", return_value=cached_index
        ), mock.patch.object(
            lna, "prepare_latest_revision", return_value=prepared
        ):
            result = lna.plan_tracked_revision_upgrades(
                series, stacks, {"lists": []}, Path(tmp)
            )

        self.assertEqual(result[0]["status"], "upgrade")
        self.assertEqual(result[0]["selected_indices"], [1, 2, 3, 4])
        self.assertEqual(result[0]["removed_subjects"], ["iommu: removed"])

    def test_partial_reference_replays_matching_public_mail_patches(self):
        commits = [
            {
                "sha": "b" * 40,
                "classification": "FROMLIST",
                "normalized_subject": "qcom: patch 2",
                "tracking": {"index": 3, "message_id": "old-v1-3-x@example.com"},
            },
            {
                "sha": "c" * 40,
                "classification": "FROMLIST",
                "normalized_subject": "qcom: patch 3",
                "tracking": {"index": 4, "message_id": "old-v1-4-x@example.com"},
            },
        ]
        series = [{
            "id": "partial",
            "branch": "early/hwe/nord-next",
            "version": 1,
            "message_ids": [item["tracking"]["message_id"] for item in commits],
            "commits": commits,
            "normalized_subjects": ["qcom: second", "qcom: third"],
            "complete": False,
        }]
        stacks = [{
            "branch": "early/hwe/nord-next",
            "statuses": {item["sha"]: "apply" for item in commits},
        }]
        with tempfile.TemporaryDirectory() as tmp:
            mbox = Path(tmp) / "full.mbx"
            mbox.write_text(
                "".join(
                    "From sender@example.com Thu Jan  1 00:00:00 1970\n"
                    f"Message-ID: <mail-{index}@example.com>\n"
                    f"Subject: [PATCH {index}/3] qcom: patch {index}\n"
                    "From: Sender <sender@example.com>\n\nbody\n\n"
                    for index in range(1, 4)
                ),
                encoding="utf-8",
            )
            prepared = {
                "path": str(mbox),
                "version": 1,
                "patches": [
                    {
                        "message_id": f"mail-{index}@example.com",
                        "index": index,
                        "normalized_subject": f"qcom: patch {index}",
                    }
                    for index in range(1, 4)
                ],
            }
            with mock.patch.object(
                lna, "prepare_latest_revision", return_value=prepared
            ):
                result = lna.plan_tracked_revision_upgrades(
                    series, stacks, {"lists": []}, Path(tmp)
                )
            selected = lna.parse_apply_mbox(Path(result[0]["mbox"]))
        self.assertEqual(result[0]["status"], "mail")
        self.assertTrue(result[0]["reference_partial"])
        self.assertEqual([patch["index"] for patch in selected["patches"]], [2, 3])

    def test_plan_new_mail_series_requires_platform_subject_and_target(self):
        lore = {"lists": [{"observed_patches": [{
            "message_id": "new-nord@example.com",
            "subject": "[PATCH] arm64: dts: qcom: nord: Add device",
            "updated": "2026-12-03T01:00:00+00:00",
            "in_reply_to": "",
            "series": {"version": 1, "index": 1, "total": 1},
        }]}]}
        prepared = {
            "path": "/tmp/new-nord.mbx",
            "version": 1,
            "patches": [{
                "message_id": "new-nord@example.com",
                "subject": "[PATCH] arm64: dts: qcom: nord: Add device",
                "normalized_subject": "arm64: dts: qcom: nord: add device",
                "version": 1,
                "index": 1,
                "total": 1,
                "touched_paths": ["arch/arm64/boot/dts/qcom/nord.dtsi"],
                "content": '+\tcompatible = "qcom,nord-device";\n',
            }],
        }
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            lna, "prepare_latest_revision", return_value=prepared
        ):
            result = lna.plan_new_mail_series(
                {"platform": "nord", "aliases": ["nord"]},
                lore,
                [],
                [],
                Path(tmp),
            )
        self.assertEqual(result[0]["status"], "new")
        self.assertTrue(result[0]["evidence"]["high_confidence"])

    def test_summary_reports_candidate_stack_and_replaced_series(self):
        run = {
            "platform": "nord",
            "run_id": "run_nord_next-20261202_test",
            "created_at": "2026-12-03T00:00:00+00:00",
            "analysis": {
                "verdict": "UPDATED",
                "preflight": [],
                "stages": [],
                "reference_stacks": [{"commits": [{}] * 5}],
                "revision_upgrades": [{
                    "id": "upgrade-1",
                    "status": "upgrade",
                    "title": "arm64: dts: qcom: nord: Add SoCCP",
                    "old_version": 3,
                    "new_version": 4,
                    "old_commits": ["a", "b"],
                    "selected_indices": [1, 2, 3],
                }],
                "replay": [{
                    "applied": [{}, {}],
                    "upstreamed": [{}],
                    "replaced": [{
                        "status": "complete",
                        "upgrade_id": "upgrade-1",
                        "old_commits": ["a", "b"],
                        "applied": [{}, {}, {}],
                    }],
                    "new_series": [{
                        "status": "complete",
                        "applied": [{}],
                    }],
                    "resolved_conflicts": [{
                        "subject": "FROMLIST: arm64: qcom: Nord conflict",
                        "files": ["arch/arm64/nord.dts"],
                        "resolution": "git-rerere",
                    }],
                    "conflict": None,
                }],
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            summary = lna.summary_markdown(run, Path(tmp))
        self.assertIn("Candidate stack: 6 commits", summary)
        self.assertIn("- reference: 5 commits", summary)
        self.assertIn("- retained: 2", summary)
        self.assertIn("- replayed from mailing list: 0", summary)
        self.assertIn("- replaced by newer mail revision: 2", summary)
        self.assertIn("- already upstream: 1", summary)
        self.assertIn("- new mail series: 1 (1 patches)", summary)
        self.assertIn(
            "- arm64: dts: qcom: nord: Add SoCCP: v3 -> v4 (3 patches)",
            summary,
        )
        self.assertIn("Auto-resolved conflicts: 1 patches", summary)
        self.assertIn(
            "- arm64: qcom: Nord conflict [git-rerere]: arch/arm64/nord.dts",
            summary,
        )

    def test_summary_deduplicates_mail_conflicts_by_message_id(self):
        conflict = {
            "status": "conflict",
            "patch_subject": "[PATCH v2] arm64: dts: qcom: nord: Add device",
            "message_id": "patch-v2@example.com",
            "files": ["arch/arm64/boot/dts/qcom/nord.dtsi"],
        }
        run = {
            "platform": "nord",
            "run_id": "run_nord_next-test",
            "created_at": "2026-12-10T00:00:00+00:00",
            "analysis": {
                "verdict": "UPDATED",
                "preflight": [],
                "stages": [],
                "reference_stacks": [],
                "revision_upgrades": [],
                "mail_apply_checks": [conflict, dict(conflict)],
                "replay": [{
                    "applied": [],
                    "upstreamed": [],
                    "replaced": [],
                    "new_series": [],
                    "resolved_conflicts": [],
                    "conflict": None,
                }],
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            summary = lna.summary_markdown(run, Path(tmp))
        self.assertIn("Mail conflicts requiring resend: 1 patches", summary)
        self.assertEqual(summary.count("Message-ID: patch-v2@example.com"), 1)

    def test_summary_combines_clean_linux_next_and_resolved_mail_conflicts(self):
        run = {
            "platform": "maili",
            "run_id": "run_maili_next-test",
            "created_at": "2026-12-12T00:00:00+00:00",
            "analysis": {
                "verdict": "UPDATED",
                "preflight": [],
                "stages": [],
                "reference_stacks": [],
                "revision_upgrades": [],
                "mail_apply_checks": [{
                    "status": "conflict",
                    "patch_subject": "[PATCH v7 2/3] dt-bindings: phy: qcom,x1e80100-csi2-phy: Add Hawi and Maili compatibles",
                    "message_id": "hawi-maili-v7-2@example.com",
                    "files": ["Documentation/devicetree/bindings/phy/qcom,x1e80100-csi2-phy.yaml"],
                }],
                "replay": [{
                    "applied": [],
                    "upstreamed": [],
                    "replaced": [],
                    "new_series": [{
                        "status": "complete",
                        "patch_count": 1,
                        "applied": [],
                        "resolved_conflicts": [{
                            "source": "mail",
                            "needs_resend": True,
                            "resolved": True,
                            "resolution": "external-resolver",
                            "subject": "[PATCH v7 3/3] phy: qcom-mipi-csi2: Add Hawi support",
                            "message_id": "hawi-maili-v7-3@example.com",
                            "files": ["drivers/phy/qualcomm/phy-qcom-mipi-csi2-core.c"],
                        }],
                    }],
                    "resolved_conflicts": [],
                    "conflict": None,
                }],
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            summary = lna.summary_markdown(run, Path(tmp))
        self.assertIn("Mail conflicts requiring resend: 2 patches", summary)
        self.assertEqual(summary.count("Message-ID:"), 2)

    def test_new_series_is_applied_before_trailing_workaround(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            (repo / "README").write_text("base\n", encoding="utf-8")
            self.git(repo, "add", "README")
            self.git(repo, "commit", "-m", "base")
            base = self.git(repo, "rev-parse", "HEAD")

            (repo / "reference").write_text("reference\n", encoding="utf-8")
            self.git(repo, "add", "reference")
            self.git(repo, "commit", "-m", "FROMLIST: qcom: reference")
            reference_sha = self.git(repo, "rev-parse", "HEAD")
            (repo / "workaround").write_text("workaround\n", encoding="utf-8")
            self.git(repo, "add", "workaround")
            self.git(repo, "commit", "-m", "WORKAROUND: qcom: board boot")
            workaround_sha = self.git(repo, "rev-parse", "HEAD")

            self.git(repo, "reset", "--hard", base)
            (repo / "mail-new").write_text("mail\n", encoding="utf-8")
            self.git(repo, "add", "mail-new")
            self.git(repo, "commit", "-m", "qcom: nord: mail patch")
            mbox = Path(tmp) / "new.mbx"
            mbox.write_bytes(subprocess.run(
                ["git", "format-patch", "--stdout", "-1", "HEAD"],
                cwd=repo,
                check=True,
                stdout=subprocess.PIPE,
            ).stdout)
            self.git(repo, "reset", "--hard", base)

            replay = lna.replay_reference_stack(
                repo,
                {
                    "branch": "early/hwe/nord-next",
                    "commits": [
                        {
                            "sha": reference_sha,
                            "subject": "FROMLIST: qcom: reference",
                            "classification": "FROMLIST",
                        },
                        {
                            "sha": workaround_sha,
                            "subject": "WORKAROUND: qcom: board boot",
                            "classification": "WORKAROUND",
                        },
                    ],
                },
                {reference_sha: "apply", workaround_sha: "apply"},
                new_series=[{
                    "status": "new",
                    "thread_id": "new@example.com",
                    "message_id": "new@example.com",
                    "version": 1,
                    "mbox": str(mbox),
                }],
            )
            self.assertEqual(replay["status"], "complete")
            self.assertEqual(
                self.git(repo, "log", "-3", "--format=%s").splitlines(),
                [
                    "WORKAROUND: qcom: board boot",
                    "FROMLIST: qcom: nord: mail patch",
                    "FROMLIST: qcom: reference",
                ],
            )

    def test_replay_replaces_old_series_with_prepared_mbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            (repo / "README").write_text("base\n", encoding="utf-8")
            self.git(repo, "add", "README")
            self.git(repo, "commit", "-m", "base")
            base = self.git(repo, "rev-parse", "HEAD")

            (repo / "old-one").write_text("v1\n", encoding="utf-8")
            self.git(repo, "add", "old-one")
            self.git(repo, "commit", "-m", "FROMLIST: qcom: old one")
            old_one = self.git(repo, "rev-parse", "HEAD")
            (repo / "old-two").write_text("v1\n", encoding="utf-8")
            self.git(repo, "add", "old-two")
            self.git(repo, "commit", "-m", "FROMLIST: qcom: old two")
            old_two = self.git(repo, "rev-parse", "HEAD")

            self.git(repo, "reset", "--hard", base)
            (repo / "new-one").write_text("v2\n", encoding="utf-8")
            self.git(repo, "add", "new-one")
            self.git(repo, "commit", "-m", "qcom: new one")
            (repo / "new-two").write_text("v2\n", encoding="utf-8")
            self.git(repo, "add", "new-two")
            self.git(repo, "commit", "-m", "qcom: new two")
            mbox = Path(tmp) / "v2.mbx"
            formatted = subprocess.run(
                ["git", "format-patch", "--stdout", "--reroll-count=2", f"{base}..HEAD"],
                cwd=repo,
                check=True,
                stdout=subprocess.PIPE,
            ).stdout
            mbox.write_bytes(formatted)
            self.git(repo, "reset", "--hard", base)

            stack = {
                "branch": "early/hwe/nord-next",
                "commits": [
                    {"sha": old_one, "subject": "FROMLIST: qcom: old one"},
                    {"sha": old_two, "subject": "FROMLIST: qcom: old two"},
                ],
            }
            replay = lna.replay_reference_stack(
                repo,
                stack,
                {old_one: "apply", old_two: "apply"},
                upgrades=[{
                    "id": "upgrade1",
                    "branch": "early/hwe/nord-next",
                    "status": "upgrade",
                    "old_commits": [old_one, old_two],
                    "mbox": str(mbox),
                }],
            )
            self.assertEqual(replay["status"], "complete")
            self.assertEqual(len(replay["replaced"][0]["applied"]), 2)
            subjects = self.git(repo, "log", "-2", "--format=%s").splitlines()
            self.assertEqual(
                subjects,
                ["FROMLIST: qcom: new two", "FROMLIST: qcom: new one"],
            )
            self.assertTrue((repo / "new-one").exists())
            self.assertFalse((repo / "old-one").exists())

    def test_repeated_partial_series_get_distinct_selected_mboxes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            (repo / "base").write_text("base\n", encoding="utf-8")
            self.git(repo, "add", "base")
            self.git(repo, "commit", "-m", "base")
            base = self.git(repo, "rev-parse", "HEAD")
            for name in ("one", "two", "three"):
                (repo / name).write_text(f"{name}\n", encoding="utf-8")
                self.git(repo, "add", name)
                self.git(repo, "commit", "-m", f"qcom: {name}")
            mbox = root / "v2.mbx"
            formatted = subprocess.run(
                ["git", "format-patch", "--stdout", "--reroll-count=2", f"{base}..HEAD"],
                cwd=repo,
                check=True,
                stdout=subprocess.PIPE,
            ).stdout
            mbox.write_bytes(formatted)
            prepared = lna.parse_apply_mbox(mbox)

            series = [
                {
                    "id": "same-series",
                    "branch": "early/hwe/nord-next",
                    "version": 1,
                    "message_ids": ["old-v1-1-series@example.com"],
                    "normalized_subjects": ["qcom: one"],
                    "complete": False,
                    "commits": [{
                        "sha": "1" * 40,
                        "subject": "FROMLIST: qcom: one",
                        "normalized_subject": "qcom: one",
                        "classification": "FROMLIST",
                        "tracking": {"index": 1, "message_id": "old-v1-1-series@example.com"},
                    }],
                },
                {
                    "id": "same-series",
                    "branch": "early/hwe/nord-next",
                    "version": 1,
                    "message_ids": ["old-v1-3-series@example.com"],
                    "normalized_subjects": ["qcom: three"],
                    "complete": False,
                    "commits": [{
                        "sha": "3" * 40,
                        "subject": "FROMLIST: qcom: three",
                        "normalized_subject": "qcom: three",
                        "classification": "FROMLIST",
                        "tracking": {"index": 3, "message_id": "old-v1-3-series@example.com"},
                    }],
                },
            ]
            stacks = [{
                "branch": "early/hwe/nord-next",
                "statuses": {"1" * 40: "apply", "3" * 40: "apply"},
            }]
            with mock.patch.object(lna, "prepare_latest_revision", return_value=prepared):
                result = lna.plan_tracked_revision_upgrades(
                    series,
                    stacks,
                    {"lists": []},
                    root,
                )

            self.assertNotEqual(result[0]["mbox"], result[1]["mbox"])
            self.assertEqual(result[0]["selected_indices"], [1])
            self.assertEqual(result[1]["selected_indices"], [3])
            self.assertIn("qcom: one", Path(result[0]["mbox"]).read_text(encoding="utf-8"))
            self.assertIn("qcom: three", Path(result[1]["mbox"]).read_text(encoding="utf-8"))

    def test_apply_prepared_series_skips_message_id_already_in_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            target = repo / "feature"
            target.write_text("base\n", encoding="utf-8")
            self.git(repo, "add", "feature")
            self.git(
                repo,
                "commit",
                "-m",
                "base",
                "-m",
                "Message-ID: <feature-v1@example.com>",
            )
            base = self.git(repo, "rev-parse", "HEAD")
            target.write_text("new\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "qcom: feature")
            mbox = Path(tmp) / "feature.mbx"
            formatted = subprocess.run(
                [
                    "git",
                    "format-patch",
                    "--stdout",
                    "--add-header=Message-ID: <feature-v1@example.com>",
                    f"{base}..HEAD",
                ],
                cwd=repo,
                check=True,
                stdout=subprocess.PIPE,
            ).stdout
            mbox.write_bytes(formatted)

            self.git(repo, "reset", "--hard", base)
            first = lna.apply_prepared_series(repo, mbox, history_base=base)
            second = lna.apply_prepared_series(repo, mbox, history_base=base)

            self.assertEqual(first["status"], "complete")
            self.assertEqual(second["status"], "complete")
            self.assertEqual(len(first["applied"]), 1)
            self.assertEqual(second["applied"], [])
            self.assertEqual(self.git(repo, "log", "--format=%s", f"{base}..HEAD"), "FROMLIST: qcom: feature")

    def test_parse_atom_entries_and_patch_series_metadata(self):
        content = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <id>https://lore.kernel.org/linux-arm-msm/cover@example.com/</id>
            <title>[PATCH v3 0/2] arm64: qcom: update nord</title>
            <updated>2026-12-03T01:02:03Z</updated>
            <link rel="alternate" href="https://lore.kernel.org/linux-arm-msm/cover@example.com/" />
            <author><name>Example</name><email>author@example.com</email></author>
          </entry>
        </feed>"""
        entries = lna.parse_atom_entries(content)
        self.assertEqual(entries[0]["message_id"], "cover@example.com")
        self.assertEqual(entries[0]["author_name"], "Example")
        self.assertEqual(
            lna.patch_subject_metadata(entries[0]["subject"]),
            {"version": 3, "index": 0, "total": 2},
        )
        self.assertTrue(lna.is_series_representative(entries[0]["subject"]))
        self.assertFalse(lna.is_series_representative("[PATCH v3 2/2] qcom: done"))
        self.assertFalse(lna.is_series_representative("Re: [PATCH] qcom: reply"))
        cover = {
            "message_id": "cover@example.com",
            "subject": "[PATCH v3 0/2] qcom: series",
        }
        first = {
            "message_id": "first@example.com",
            "subject": "[PATCH v3 1/2] qcom: first",
            "in_reply_to": "cover@example.com",
        }
        self.assertTrue(
            lna.is_cover_duplicate(
                first,
                {"cover@example.com": cover, "first@example.com": first},
            )
        )

    def test_discover_lore_candidates_persists_watermark_and_pending(self):
        content = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <id>https://lore.kernel.org/linux-arm-msm/one@example.com/</id>
            <title>[PATCH] qcom: first</title>
            <updated>2026-12-03T01:00:00Z</updated>
            <link href="https://lore.kernel.org/linux-arm-msm/one@example.com/" />
          </entry>
          <entry>
            <id>https://lore.kernel.org/linux-arm-msm/two@example.com/</id>
            <title>[PATCH v2 0/3] qcom: second</title>
            <updated>2026-12-03T02:00:00Z</updated>
            <link href="https://lore.kernel.org/linux-arm-msm/two@example.com/" />
          </entry>
        </feed>"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = lna.Paths(
                root=root,
                profiles=root / "profiles",
                state=root / "state",
                workspace=root / "workspace",
                cache=root / "cache",
            )
            run_path = paths.workspace / "run"
            profile = {
                "platform": "nord",
                "mail_max_downloads": 1,
                "mailing_lists": [
                    {
                        "name": "linux-arm-msm",
                        "archive": "https://lore.kernel.org/linux-arm-msm/",
                        "feed": "https://example.invalid/linux-arm-msm.atom",
                    }
                ],
            }
            downloaded = {
                "status": "downloaded",
                "returncode": 0,
                "files": [],
                "mboxes": [],
            }
            with mock.patch.object(lna, "fetch_url", return_value=content), mock.patch.object(
                lna, "download_lore_thread", return_value=downloaded
            ) as download:
                result = lna.discover_lore_candidates(
                    paths, profile, set(), run_path
                )

            self.assertEqual(download.call_count, 1)
            self.assertEqual(len(result["lists"][0]["candidates"]), 2)
            self.assertEqual(
                [item["status"] for item in result["lists"][0]["candidates"]],
                ["downloaded", "deferred"],
            )
            state = json.loads((paths.state / "nord.mail.json").read_text())
            self.assertEqual(
                state["lists"]["linux-arm-msm"]["watermark"],
                "2026-12-03T02:00:00+00:00",
            )
            self.assertEqual(
                state["lists"]["linux-arm-msm"]["pending"][0]["message_id"],
                "two@example.com",
            )

    def test_discover_lore_candidates_recovers_from_future_watermark(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = lna.Paths(
                root=root,
                profiles=root / "profiles",
                state=root / "state",
                workspace=root / "workspace",
                cache=root / "cache",
            )
            state_path = paths.state / "nord.mail.json"
            lna.atomic_write_json(
                state_path,
                {
                    "schema_version": lna.SCHEMA_VERSION,
                    "platform": "nord",
                    "lists": {
                        "linux-arm-msm": {
                            "watermark": "2999-12-12T23:14:22+00:00",
                            "seen_message_ids": [],
                            "pending": [],
                        }
                    },
                },
            )
            profile = {
                "platform": "nord",
                "mail_max_downloads": 2,
                "mailing_lists": [
                    {
                        "name": "linux-arm-msm",
                        "archive": "https://lore.kernel.org/linux-arm-msm/",
                    }
                ],
            }
            entries = [
                {
                    "message_id": "current@example.com",
                    "subject": "[PATCH] arm64: qcom: update nord",
                    "updated": "2026-12-10T08:00:00+00:00",
                    "link": "https://lore.kernel.org/r/current@example.com",
                    "author_name": "Example",
                    "author_email": "author@example.com",
                    "in_reply_to": "",
                },
                {
                    "message_id": "future@example.com",
                    "subject": "[PATCH] arm64: qcom: future dated nord",
                    "updated": "2999-12-13T08:00:00+00:00",
                    "link": "https://lore.kernel.org/r/future@example.com",
                    "author_name": "Example",
                    "author_email": "author@example.com",
                    "in_reply_to": "",
                },
            ]
            downloaded = {
                "status": "downloaded",
                "returncode": 0,
                "files": [],
                "mboxes": [],
            }
            with mock.patch.object(
                lna,
                "search_lore",
                return_value=("https://lore.kernel.org/search", entries),
            ) as search, mock.patch.object(
                lna, "download_lore_thread", return_value=downloaded
            ):
                result = lna.discover_lore_candidates(paths, profile, set(), paths.workspace / "run")

            search.assert_called_once_with(profile["mailing_lists"][0], "")
            self.assertEqual(result["lists"][0]["fresh_count"], 2)
            state = json.loads(state_path.read_text())
            self.assertEqual(
                state["lists"]["linux-arm-msm"]["watermark"],
                "2026-12-10T08:00:00+00:00",
            )

    def test_run_id_includes_base_and_readable_timestamp(self):
        self.assertEqual(
            lna.run_id("nord", "next-20261202", "20261203-070655"),
            "run_nord_next-20261202_20261203-070655",
        )

    def test_reference_selectors_support_legacy_and_multiple_branches(self):
        reference = {
            "branch": "legacy/nord",
            "branches": ["early/hwe/nord-next", "legacy/nord"],
            "branch_patterns": ["*nord*", "*nord*"],
        }
        self.assertEqual(
            lna.reference_selectors(reference),
            {
                "branches": ["legacy/nord", "early/hwe/nord-next"],
                "branch_patterns": ["*nord*"],
            },
        )

    def test_atomic_write_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state" / "nord.json"
            lna.atomic_write_json(path, {"platform": "nord"})
            self.assertEqual(json.loads(path.read_text()), {"platform": "nord"})

    def test_ai_tool_selects_first_available_provider(self):
        with mock.patch.object(
            lna.shutil,
            "which",
            side_effect=lambda name: "/usr/bin/claude" if name == "claude" else None,
        ):
            resolver = lna.detect_ai_tool()

        self.assertIsNotNone(resolver)
        self.assertEqual(resolver["provider"], "claude")
        self.assertEqual(resolver["command"][0], "/usr/bin/claude")
        self.assertIn("{prompt}", resolver["command"])

    def test_ai_tool_is_optional_when_no_provider_exists(self):
        with mock.patch.object(lna.shutil, "which", return_value=None):
            resolver = lna.detect_ai_tool()

        self.assertIsNone(resolver)

    def test_make_plan_dry_run_is_not_blocked_by_failed_checks(self):
        profile = {"platform": "nord", "base": {"tag_pattern": "next-*"}, "reference": {}}
        checks = [lna.Check("remote:reference", "FAIL", "missing")]
        plan = lna.make_plan(profile, {"dry_run": "true"}, checks)
        self.assertEqual(plan["verdict"], "DRY_RUN")
        self.assertEqual(plan["blocking_checks"][0]["name"], "remote:reference")

    def test_make_plan_enables_opt_in_build(self):
        profile = {"platform": "komali", "base": {}, "reference": {}}

        plan = lna.make_plan(profile, {"build": "true"}, [])

        build_stage = next(item for item in plan["stages"] if item["name"] == "build")
        self.assertTrue(plan["mode"]["build"])
        self.assertEqual(build_stage["status"], "planned")

    def test_run_kernel_build_uses_profile_configuration(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            lna.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)
        ) as run:
            root = Path(tmp)
            result = lna.run_kernel_build(
                root / "kernel",
                root / "build",
                {
                    "arch": "arm64",
                    "cross_compile": "aarch64-linux-gnu-",
                    "config": "defconfig",
                    "targets": ["Image.gz", "dtbs"],
                },
                192,
                root / "build.log",
                configure=True,
            )

        self.assertEqual(result["status"], "passed")
        self.assertEqual(run.call_count, 2)
        self.assertIn("ARCH=arm64", run.call_args_list[0].args[0])
        self.assertIn("CROSS_COMPILE=aarch64-linux-gnu-", run.call_args_list[0].args[0])
        self.assertEqual(run.call_args_list[0].args[0][-1], "defconfig")
        self.assertIn("-j192", run.call_args_list[1].args[0])
        self.assertEqual(run.call_args_list[1].args[0][-2:], ["Image.gz", "dtbs"])

    def test_build_candidate_commits_only_successful_ai_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "kernel"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            source = repo / "driver.c"
            source.write_text("broken\n", encoding="utf-8")
            self.git(repo, "add", "driver.c")
            self.git(repo, "commit", "-m", "candidate")
            base = self.git(repo, "rev-parse", "HEAD")

            def repair(*args, **kwargs):
                source.write_text("fixed\n", encoding="utf-8")
                return {"status": "changed", "provider": "codex", "files": ["driver.c"]}

            builds = [
                {"status": "failed", "error": "compile failed", "tail": "error"},
                {"status": "passed", "tail": "ok"},
            ]
            with mock.patch.object(lna, "run_kernel_build", side_effect=builds), mock.patch.object(
                lna, "repair_build_with_external", side_effect=repair
            ), mock.patch.object(lna, "finalize_candidate_repository"):
                result = lna.build_candidate(
                    root / "cache.git",
                    repo,
                    root / "run",
                    {"platform": "komali", "build": {}},
                    {},
                    "candidate",
                    base,
                    {"provider": "codex", "command": [], "timeout_seconds": 1},
                    root / "git.log",
                )

            self.assertEqual(result["status"], "passed")
            self.assertTrue(result.get("fixup_commit"))
            self.assertEqual(
                self.git(repo, "log", "-1", "--format=%s"),
                "FIXUP: build: repair komali candidate",
            )
            self.assertEqual(source.read_text(encoding="utf-8"), "fixed\n")

    def test_build_candidate_discards_failed_ai_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "kernel"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            source = repo / "driver.c"
            source.write_text("original\n", encoding="utf-8")
            self.git(repo, "add", "driver.c")
            self.git(repo, "commit", "-m", "candidate")
            base = self.git(repo, "rev-parse", "HEAD")

            def failed_repair(*args, **kwargs):
                source.write_text("unverified\n", encoding="utf-8")
                (repo / "notes.txt").write_text("temporary\n", encoding="utf-8")
                return {"status": "failed", "error": "resolver failed"}

            failure = {"status": "failed", "error": "compile failed", "tail": "error"}
            with mock.patch.object(lna, "run_kernel_build", return_value=failure), mock.patch.object(
                lna, "repair_build_with_external", side_effect=failed_repair
            ):
                result = lna.build_candidate(
                    root / "cache.git",
                    repo,
                    root / "run",
                    {"platform": "komali", "build": {}},
                    {},
                    "candidate",
                    base,
                    {"provider": "codex", "command": [], "timeout_seconds": 1},
                    root / "git.log",
                )

            self.assertEqual(result["status"], "failed")
            self.assertEqual(source.read_text(encoding="utf-8"), "original\n")
            self.assertFalse((repo / "notes.txt").exists())
            self.assertEqual(self.git(repo, "rev-parse", "HEAD"), base)

    def test_select_reference_branches_supports_explicit_and_patterns(self):
        selected = lna.select_reference_branches(
            {
                "branches": ["early/hwe/nord"],
                "branch_patterns": ["tech/*"],
            },
            {
                "early/hwe/nord": "a" * 40,
                "tech/net/eth": "b" * 40,
                "other": "c" * 40,
            },
        )
        self.assertEqual(selected, ["early/hwe/nord", "tech/net/eth"])

    def test_reference_stack_keeps_unprefixed_commit_above_next_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
            self.git(repo, "config", "user.name", "Test User")
            self.git(repo, "config", "user.email", "test@example.com")
            target = repo / "README"
            target.write_text("base\n", encoding="utf-8")
            self.git(repo, "add", "README")
            self.git(repo, "commit", "-m", "linux-next base")
            base_sha = self.git(repo, "rev-parse", "HEAD")
            self.git(repo, "tag", "-a", "next-20261214", "-m", "linux-next tag")

            target.write_text("first\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "FROMLIST: qcom: first patch")
            first_sha = self.git(repo, "rev-parse", "HEAD")
            target.write_text("ordinary\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "qcom: internal reference patch")
            ordinary_sha = self.git(repo, "rev-parse", "HEAD")
            target.write_text("fixup\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "FIXUP: qcom: final patch")
            fixup_sha = self.git(repo, "rev-parse", "HEAD")

            stack = lna.reference_stack(repo, "HEAD")

        self.assertEqual(stack["base"]["sha"], base_sha)
        self.assertEqual(stack["base"]["tag"], "next-20261214")
        self.assertEqual(
            [commit["sha"] for commit in stack["commits"]],
            [first_sha, ordinary_sha, fixup_sha],
        )
        self.assertEqual(
            [commit["classification"] for commit in stack["commits"]],
            ["FROMLIST", "REFERENCE", "FIXUP"],
        )

    def test_execute_fetch_update_uses_persistent_cache_and_creates_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            self.git(source, "init", "-b", "main")
            self.git(source, "config", "user.name", "Test User")
            self.git(source, "config", "user.email", "test@example.com")
            (source / "README").write_text("base\n", encoding="utf-8")
            self.git(source, "add", "README")
            self.git(source, "commit", "-m", "base")
            self.git(source, "tag", "v7.3")
            self.git(source, "tag", "next-20261202")
            (source / "README").write_text("latest\n", encoding="utf-8")
            self.git(source, "commit", "-am", "latest")
            latest_sha = self.git(source, "rev-parse", "HEAD")
            self.git(source, "tag", "v7.4-rc1")
            self.git(source, "tag", "next-20261203")
            self.git(source, "switch", "-c", "early/hwe/nord-next")
            (source / "nord").write_text("topic\n", encoding="utf-8")
            self.git(source, "add", "nord")
            self.git(source, "commit", "-m", "FROMLIST: topic")
            topic_sha = self.git(source, "rev-parse", "HEAD")

            paths = lna.Paths(
                root=root,
                profiles=root / "profiles",
                state=root / "state",
                workspace=root / "workspace",
                cache=root / "cache",
            )
            profile = {
                "platform": "nord",
                "base": {
                    "url": str(source),
                    "tag_pattern": "next-*",
                },
                "mainline": {"url": str(source), "branch": "main"},
                "reference": {
                    "url": str(source),
                    "branches": ["early/hwe/nord-next"],
                    "optional": False,
                },
            }
            analysis = lna.make_plan(profile, {}, [])
            run_path = paths.workspace / "run_test"
            run_path.mkdir(parents=True)

            sync = lna.execute_fetch_update(
                paths,
                profile,
                {},
                analysis,
                "run_test",
                run_path,
                "20261203-070655",
            )

            run_path = Path(analysis["_runtime"]["run_path"])

            self.assertEqual(sync["base"]["tag"], "next-20261203")
            self.assertEqual(sync["base"]["sha"], latest_sha)
            self.assertEqual(
                sync["references"][0]["branch"], "early/hwe/nord-next"
            )
            self.assertNotEqual(self.git(run_path / "kernel", "rev-parse", "HEAD"), latest_sha)
            self.assertEqual(
                self.git(run_path / "kernel", "log", "-1", "--format=%s"),
                "FROMLIST: topic",
            )
            self.assertEqual(
                [
                    line.split(" ", 1)[1]
                    for line in self.git(
                        run_path / "kernel", "log", "--oneline"
                    ).splitlines()
                ],
                ["FROMLIST: topic", "latest"],
            )
            self.assertTrue((paths.cache / "kernel.git" / "HEAD").exists())
            self.assertEqual(
                self.git(
                    run_path / "kernel",
                    "rev-parse",
                    "refs/remotes/reference/early/hwe/nord-next",
                ),
                topic_sha,
            )
            self.assertEqual(
                self.git(run_path / "kernel", "config", "--get", "rerere.enabled"),
                "true",
            )
            self.assertEqual(
                self.git(run_path / "kernel", "config", "--get", "rerere.autoupdate"),
                "true",
            )
            candidate_rerere = run_path / "kernel" / ".git" / "rr-cache"
            self.assertTrue(candidate_rerere.is_symlink())
            self.assertEqual(
                candidate_rerere.resolve(),
                (paths.cache / "kernel.git" / "rr-cache").resolve(),
            )
            self.git(
                paths.cache / "kernel.git",
                "rev-parse",
                f"refs/heads/{sync['candidate']['branch']}",
            )
            self.assertEqual(analysis["verdict"], "UPDATED")
            self.assertEqual(analysis["reference_stacks"][0]["commits"][0]["sha"], topic_sha)
            self.assertEqual(analysis["upstream"]["counts"]["carried"], 1)

            second_analysis = lna.make_plan(profile, {}, [])
            second_run_path = paths.workspace / "run_test_2"
            second_run_path.mkdir(parents=True)
            second_sync = lna.execute_fetch_update(
                paths,
                profile,
                {},
                second_analysis,
                "run_test_2",
                second_run_path,
                "20261203-070656",
            )
            second_run_path = Path(second_analysis["_runtime"]["run_path"])
            self.assertEqual(second_sync["base"]["sha"], latest_sha)
            self.assertEqual(
                self.git(second_run_path / "kernel", "log", "-1", "--format=%s"),
                "FROMLIST: topic",
            )
            self.assertNotEqual(
                sync["candidate"]["branch"], second_sync["candidate"]["branch"]
            )

    def test_execute_update_applies_new_series_without_reference_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            self.git(source, "init", "-b", "main")
            self.git(source, "config", "user.name", "Test User")
            self.git(source, "config", "user.email", "test@example.com")
            (source / "README").write_text("base\n", encoding="utf-8")
            self.git(source, "add", "README")
            self.git(source, "commit", "-m", "base")
            self.git(source, "tag", "v7.3")
            self.git(source, "tag", "v7.4-rc1")
            self.git(source, "tag", "next-20261203")
            self.git(source, "branch", "mainline")
            (source / "nord-new").write_text("mail\n", encoding="utf-8")
            self.git(source, "add", "nord-new")
            self.git(source, "commit", "-m", "arm64: qcom: nord: add mail patch")
            mbox = root / "new-nord.mbx"
            mbox.write_bytes(subprocess.run(
                ["git", "format-patch", "--stdout", "-1", "HEAD"],
                cwd=source,
                check=True,
                stdout=subprocess.PIPE,
            ).stdout)

            paths = lna.Paths(
                root=root,
                profiles=root / "profiles",
                state=root / "state",
                workspace=root / "workspace",
                cache=root / "cache",
            )
            profile = {
                "platform": "nord",
                "aliases": ["nord"],
                "base": {"url": str(source), "tag_pattern": "next-*"},
                "mainline": {"url": str(source), "branch": "mainline"},
                "reference": {"optional": True},
                "mailing_lists": [{"name": "test", "archive": "https://example.invalid"}],
            }
            analysis = lna.make_plan(profile, {}, [])
            run_path = paths.workspace / "run_test"
            run_path.mkdir(parents=True)
            new_plan = [{
                "status": "new",
                "thread_id": "new-nord@example.com",
                "message_id": "new-nord@example.com",
                "version": 1,
                "mbox": str(mbox),
            }]
            with mock.patch.object(
                lna,
                "discover_lore_candidates",
                return_value={"lists": [], "state_path": "test", "max_downloads": 0},
            ), mock.patch.object(
                lna, "plan_new_mail_series", return_value=new_plan
            ):
                sync = lna.execute_fetch_update(
                    paths,
                    profile,
                    {},
                    analysis,
                    "run_test",
                    run_path,
                    "20261203-090000",
                )

            candidate = Path(sync["candidate"]["path"])
            self.assertEqual(analysis["verdict"], "UPDATED")
            self.assertEqual(
                self.git(candidate, "log", "-1", "--format=%s"),
                "FROMLIST: arm64: qcom: nord: add mail patch",
            )
            self.assertTrue((candidate / "nord-new").exists())

            lna.persist_platform_stack_state(paths, profile, analysis)
            shutil.rmtree(candidate)

            second_analysis = lna.make_plan(profile, {}, [])
            second_run_path = paths.workspace / "run_test_2"
            second_run_path.mkdir(parents=True)
            with mock.patch.object(
                lna,
                "discover_lore_candidates",
                return_value={"lists": [], "state_path": "test", "max_downloads": 0},
            ), mock.patch.object(
                lna, "plan_new_mail_series", return_value=[]
            ):
                second_sync = lna.execute_fetch_update(
                    paths,
                    profile,
                    {},
                    second_analysis,
                    "run_test_2",
                    second_run_path,
                    "20261203-090001",
                )

            second_candidate = Path(second_sync["candidate"]["path"])
            self.assertEqual(second_analysis["verdict"], "UPDATED")
            self.assertEqual(
                self.git(second_candidate, "log", "-1", "--format=%s"),
                "FROMLIST: arm64: qcom: nord: add mail patch",
            )
            self.assertEqual(
                second_analysis["reference_stacks"][0]["source"], "persistent"
            )
            self.assertEqual(second_analysis["upstream"]["counts"]["carried"], 1)


if __name__ == "__main__":
    unittest.main()
