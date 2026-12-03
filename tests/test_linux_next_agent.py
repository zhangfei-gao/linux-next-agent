import json
import os
import subprocess
import tempfile
import unittest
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

    def test_cli_exposes_only_update(self):
        parser = lna.build_parser()
        self.assertEqual(parser.parse_args(["update", "platform=nord"]).command, "update")
        command = next(action for action in parser._actions if action.dest == "command")
        self.assertEqual(command.choices, ["update"])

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
                    "conflict": {"subject": "[PATCH 2/2] talos conflict"},
                }],
            },
        }]
        summary = lna.batch_summary_markdown(
            "run_all_test", "2026-12-03T00:00:00+00:00", "CONFLICT", records
        )
        self.assertIn(
            "- talos: CONFLICT, commits=0, new_mail=1 series / 2 patches, pending=2, stale=0",
            summary,
        )
        self.assertNotIn("|---|", summary)
        self.assertIn("[PATCH 2/2] talos conflict", summary)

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

    def test_message_id_tracking_and_subject_normalization(self):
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

    def test_conflict_files_are_extracted_from_git_output(self):
        error = (
            "CONFLICT (content): Merge conflict in drivers/example.c\n"
            "CONFLICT (content): Merge conflict in arch/arm64/example.dts\n"
        )
        self.assertEqual(
            lna.conflict_files_from_error(error),
            ["arch/arm64/example.dts", "drivers/example.c"],
        )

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
                }],
                "replay": [{
                    "applied": [{}, {}],
                    "upstreamed": [{}],
                    "replaced": [{
                        "status": "complete",
                        "upgrade_id": "upgrade-1",
                        "old_commits": ["a", "b"],
                        "applied": [{}, {}],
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
        self.assertIn("Candidate stack: 5 commits", summary)
        self.assertIn("- reference: 5 commits", summary)
        self.assertIn("- retained: 2", summary)
        self.assertIn("- replaced by newer mail revision: 2", summary)
        self.assertIn("- already in linux-next: 1", summary)
        self.assertIn("- new mail series: 1 (1 patches)", summary)
        self.assertIn(
            "- arm64: dts: qcom: nord: Add SoCCP: v3 -> v4 (2 patches)",
            summary,
        )
        self.assertIn("Auto-resolved conflicts: 1 patches", summary)
        self.assertIn(
            "- arm64: qcom: Nord conflict [git-rerere]: arch/arm64/nord.dts",
            summary,
        )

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

    def test_make_plan_dry_run_is_not_blocked_by_failed_checks(self):
        profile = {"platform": "nord", "base": {"tag_pattern": "next-*"}, "reference": {}}
        checks = [lna.Check("remote:reference", "FAIL", "missing")]
        plan = lna.make_plan(profile, {"dry_run": "true"}, checks)
        self.assertEqual(plan["verdict"], "DRY_RUN")
        self.assertEqual(plan["blocking_checks"][0]["name"], "remote:reference")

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
            self.git(source, "tag", "next-20261202")
            (source / "README").write_text("latest\n", encoding="utf-8")
            self.git(source, "commit", "-am", "latest")
            latest_sha = self.git(source, "rev-parse", "HEAD")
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
            self.assertTrue((paths.cache / "kernel.git" / "HEAD").exists())
            self.assertEqual(analysis["verdict"], "UPDATED")
            self.assertEqual(analysis["reference_stacks"][0]["commits"][0]["sha"], topic_sha)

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
            self.git(source, "tag", "next-20261203")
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
            self.git(
                paths.cache / "kernel.git",
                "worktree",
                "remove",
                "--force",
                str(candidate),
            )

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


if __name__ == "__main__":
    unittest.main()
