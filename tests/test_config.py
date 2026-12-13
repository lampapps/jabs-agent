import pytest

from app import config
from app.config import ConfigError

from .conftest import jid, write_config, write_job, write_rsync_job


def test_defaults_need_nothing(home):
    write_config(home, "")
    cfg = config.load_config()
    assert cfg.restic.repo_path == "" and cfg.restic.retention.keep_daily == 0
    assert cfg.restic.options.exclude_caches is True and cfg.rsync.options.delete is True
    assert cfg.email.notify_on.error.enabled is True and cfg.email.notify_on.backup_complete.enabled is False
    assert cfg.dashboard.enabled is True and cfg.allow_insecure_dashboard is False and cfg.storage.source_size is True


def test_blank_yaml_keys_use_defaults(home):
    write_config(home, "restic:\n  retention:\n  options:\n    host:\nemail:\n  to_addrs:\nrsync:\n  options:\n")
    cfg = config.load_config()
    assert cfg.restic.retention.keep_daily == 0 and cfg.email.to_addrs == [] and cfg.restic.options.host == ""


@pytest.mark.parametrize("text,where", [
    ("restic: {retention: {keep_daily: -1}}\n", "restic.retention.keep_daily"),
    ("restic: {options: {compression: zip}}\n", "restic.options.compression"),
    ("rsync: {options: {contimeout: 0}}\n", "rsync.options.contimeout"),
    ("repo_path: /r\n", "repo_path"),
    ("hostname: 'two words'\n", "hostname"),
    ("email: {to_addrs: [nope]}\n", "email.to_addrs"),
    ("storage: {volume_interval_minutes: 0}\n", "storage.volume_interval_minutes"),
    ("remotes: {'1bad': {host: h, module: m}}\n", "remotes"),
    ("remotes: {nas: {host: h, module: m, password_file: relative}}\n", "absolute"),
])
def test_invalid_config_names_the_key(home, text, where):
    write_config(home, text)
    with pytest.raises(ConfigError, match=where):
        config.load_config()


def test_missing_config_says_what_to_do(home):
    with pytest.raises(ConfigError, match="config.example.yaml"):
        config.load_config()


def test_bad_yaml_and_wrong_top_level(home):
    write_config(home, "restic: [unclosed\n")
    with pytest.raises(ConfigError, match="not valid YAML"):
        config.load_config()
    write_config(home, "- a\n- b\n")
    with pytest.raises(ConfigError, match="mapping"):
        config.load_config()


def test_a_remote_with_a_user_defaults_to_its_secret_file(home):
    write_config(home, "remotes:\n  nas: {host: h, module: m, user: bob}\n  open: {host: h, module: pub}\n")
    cfg = config.load_config()
    assert cfg.remotes["nas"].password_file == str(home / "secrets" / "nas.secret")
    assert cfg.remotes["open"].password_file == ""


class TestResticJobs:
    def load(self, home, body="", cfg_text="restic:\n  repo_path: /tmp/repo\n"):
        write_config(home, cfg_text)
        path = write_job(home, "jim-home", body)
        return config.load_job(path, config.load_config())

    def test_job_inherits_the_global_settings(self, home):
        job = self.load(home, cfg_text="restic:\n  repo_path: /r\n  verify_after_backup: false\n"
                                       "  retention: {keep_daily: 7}\n")
        assert (job.type, job.name, job.repo_path, job.verify_after_backup, job.retention.keep_daily) == (
            "restic", "jim-home", "/r", False, 7)

    def test_name_defaults_to_the_file_name(self, home):
        job = self.load(home, "paths: [/data]\n")
        assert job.name == "jim-home" and job.job_id == jid("jim-home")

    def test_tags_default_to_the_job_id_and_explicit_tags_are_kept(self, home):
        assert self.load(home, "paths: [/data]\n").tags == [jid("jim-home")]
        assert self.load(home, "paths: [/data]\ntags: [old-tag]\n").tags == ["old-tag"]

    def test_overrides_replace_only_the_keys_they_name(self, home):
        job = self.load(
            home, "paths: [/d]\nverify_after_backup: true\nretention: {keep_daily: 3}\n"
                  "restic_options: {limit_upload: 100}\nrepo_path: /other\n",
            "restic:\n  repo_path: /r\n  verify_after_backup: false\n  retention: {keep_daily: 7, keep_weekly: 4}\n"
            "  options: {compression: auto}\n")
        assert job.verify_after_backup is True and job.repo_path == "/other"
        assert (job.retention.keep_daily, job.retention.keep_weekly) == (3, 4)
        assert (job.restic_options.limit_upload, job.restic_options.compression) == (100, "auto")

    def test_prune_after_backup_defaults_to_true_and_a_job_can_override_it(self, home):
        assert self.load(home, "paths: [/d]\n", "restic:\n  repo_path: /r\n").prune_after_backup is True
        assert self.load(home, "paths: [/d]\nprune_after_backup: false\n").prune_after_backup is False
        assert self.load(home, "paths: [/d]\n", "restic:\n  repo_path: /r\n  prune_after_backup: false\n"
                         ).prune_after_backup is False
        assert self.load(home, "paths: [/d]\nprune_after_backup: true\n",
                         "restic:\n  repo_path: /r\n  prune_after_backup: false\n").prune_after_backup is True

    def test_blank_override_keeps_the_global_value(self, home):
        job = self.load(home, "paths: [/d]\nretention:\n  keep_daily:\n",
                        "restic:\n  repo_path: /r\n  retention: {keep_daily: 7}\n")
        assert job.retention.keep_daily == 7

    def test_common_excludes_come_first(self, home):
        (home / "config" / "common_exclude.yaml").write_text('- "*.tmp"\n- "node_modules/"\n')
        job = self.load(home, "paths: [/d]\nexclude: [Videos/]\n")
        assert job.exclude == ["*.tmp", "node_modules/", "Videos/"]
        job = self.load(home, "paths: [/d]\nexclude: [Videos/]\n",
                        "use_common_exclude: false\nrestic:\n  repo_path: /r\n")
        assert job.exclude == ["Videos/"]
        job = self.load(home, "paths: [/d]\nuse_common_exclude: false\n")
        assert job.exclude == []

    def test_schedules(self, home):
        job = self.load(home, 'paths: [/d]\nschedules:\n  - {cron: "0 3 * * *", enabled: true}\n'
                              '  - {cron: "0 4 * * 1"}\n')
        assert job.enabled_crons() == ["0 3 * * *"]

    @pytest.mark.parametrize("body,where", [
        ("paths: []\n", "paths"),
        ("tags: [a]\n", "paths"),
        ("paths: [/d]\nschedules: [{cron: 'not cron', enabled: true}]\n", "schedules"),
        ("paths: [/d]\nschedules: [{cron: '*/5 * * * * *'}]\n", "schedules"),
        ("paths: [/d]\nretention: {bogus: 1}\n", "retention"),
        ("paths: [/d]\nrestic_options: {compression: zip}\n", "restic_options"),
        ("paths: [/d]\nsurprise: 1\n", "surprise"),
        ("paths: [/d]\nmax_duration: -5\n", "max_duration"),
        ("paths: [/d]\nuser: 'Not A User'\n", "user"),
    ])
    def test_invalid_job_files(self, home, body, where):
        with pytest.raises(ConfigError, match=where):
            self.load(home, body)

    def test_repo_path_is_required_somewhere(self, home):
        with pytest.raises(ConfigError, match="repo_path"):
            self.load(home, "paths: [/d]\n", "dashboard: {enabled: true}\n")

    @pytest.mark.parametrize("repo", ["home/jim/backup", "backup/restic", "./repo"])
    def test_a_relative_repo_path_is_refused(self, home, repo):
        with pytest.raises(ConfigError, match="absolute path"):
            self.load(home, "paths: [/d]\n", f"restic:\n  repo_path: {repo}\n")
        with pytest.raises(ConfigError, match="absolute path"):
            self.load(home, f"paths: [/d]\nrepo_path: {repo}\n")

    @pytest.mark.parametrize("repo", ["/srv/backup", "sftp:host:/srv/repo", "s3:s3.example.com/bucket", "rest:https://h/r"])
    def test_absolute_paths_and_backend_urls_are_accepted(self, home, repo):
        assert self.load(home, "paths: [/d]\n", f"restic:\n  repo_path: '{repo}'\n").repo_path == repo

    @pytest.mark.parametrize("bad", ["home/jim/Documents", "./docs", "~/Documents"])
    def test_a_relative_backup_path_is_refused(self, home, bad):
        with pytest.raises(ConfigError, match="absolute path"):
            self.load(home, f"paths: ['{bad}']\n")

    def test_a_user_that_does_not_exist_is_refused(self, home):
        with pytest.raises(ConfigError, match="does not exist on this machine"):
            self.load(home, "paths: [/d]\nuser: jabs-no-such-user\n")


class TestRsyncJobs:
    def load(self, home, body, cfg_text=""):
        write_config(home, cfg_text)
        return config.load_job(write_rsync_job(home, "sync", body), config.load_config())

    def test_job_inherits_global_rsync_settings_and_overrides_key_by_key(self, home):
        job = self.load(home, "pairs: [{source: /a, destination: /b}]\nrsync_options: {bwlimit: 500}\n",
                        "rsync:\n  verify_after_sync: false\n  options: {delete: false, bwlimit: 100}\n")
        assert job.type == "rsync" and job.verify_after_sync is False
        assert (job.rsync.delete, job.rsync.bwlimit) == (False, 500)

    def test_a_pair_is_named_after_its_source_by_default(self, home):
        job = self.load(home, "pairs:\n  - {source: /data/photos/, destination: /b/p}\n"
                              "  - {name: other, source: /data/x, destination: /b/x}\n")
        assert [pair.name for pair in job.pairs] == ["photos", "other"]
        assert job.label(job.pairs[0]) == "sync:photos"

    def test_excludes_combine_job_and_pair(self, home):
        job = self.load(home, "exclude: [a]\nuse_common_exclude: false\n"
                              "pairs: [{source: /s, destination: /d, exclude: [b]}]\n")
        assert job.pair_excludes(job.pairs[0]) == ["a", "b"]

    def test_a_pair_backup_dir_beats_the_jobs(self, home):
        job = self.load(home, "rsync_options: {backup_dir: /bk}\npairs:\n"
                              "  - {name: a, source: /s1, destination: /d1}\n"
                              "  - {name: b, source: /s2, destination: /d2, backup_dir: /own}\n")
        assert [job.pair_backup_dir(pair) for pair in job.pairs] == ["/bk", "/own"]

    @pytest.mark.parametrize("pairs,where", [
        ("[{source: /a/b, destination: /a/b/c}]", "contain each other"),
        ("[{source: /a, destination: /b}, {source: /a, destination: /c}]", "unique"),
        ("[{name: x, source: /a, destination: /b}, {name: y, source: /b, destination: /c}]", "overlap"),
        ("[{name: x, source: /a, destination: /b}, {name: y, source: /c, destination: /b}]", "overlap"),
        ("[{source: 'nas:/a', destination: 'nas:/b'}]", "two remotes"),
    ])
    def test_invalid_pairs(self, home, pairs, where):
        with pytest.raises(ConfigError, match=where):
            self.load(home, f"pairs: {pairs}\n", "remotes:\n  nas: {host: h, module: m}\n")

    def test_a_remote_must_be_defined(self, home):
        with pytest.raises(ConfigError, match="not in `remotes:`"):
            self.load(home, "pairs: [{source: 'nas:/a', destination: /b}]\n")

    def test_the_jobs_backup_dir_cannot_apply_to_a_remote_destination(self, home):
        with pytest.raises(ConfigError, match="backup_dir"):
            self.load(home, "rsync_options: {backup_dir: /bk}\npairs: [{source: /a, destination: 'nas:/b'}]\n",
                      "remotes:\n  nas: {host: h, module: m}\n")

    @pytest.mark.parametrize("value", ["25:00", "9:00", "noon"])
    def test_stop_at_is_hh_mm(self, home, value):
        with pytest.raises(ConfigError, match="stop_at"):
            self.load(home, f"stop_at: '{value}'\npairs: [{{source: /a, destination: /b}}]\n")


class TestFindAndLoad:
    def test_find_job_by_id_file_name_job_name_or_path(self, home):
        write_config(home)
        path = write_job(home, "file-name", 'job_name: "shown-name"\npaths: [/d]\n')
        cfg = config.load_config()
        assert config.find_job("file-name", cfg).name == "shown-name"
        assert config.find_job("shown-name", cfg).path == str(path)
        assert config.find_job(str(path), cfg).name == "shown-name"
        assert config.find_job(jid("file-name"), cfg).path == str(path)
        with pytest.raises(ConfigError, match="not found"):
            config.find_job("nope", cfg)

    def test_a_job_file_without_an_id_names_the_fix(self, home):
        write_config(home)
        path = home / "config" / "jobs" / "old.yaml"
        path.write_text("type: restic\npaths: [/d]\n")
        with pytest.raises(ConfigError, match="job adopt old.yaml"):
            config.load_job(path, config.load_config())

    def test_the_templates_placeholder_id_is_refused(self, home):
        write_config(home)
        path = write_job(home, "copy", f'job_id: "{config.NIL_JOB_ID}"\npaths: [/d]\n')
        with pytest.raises(ConfigError, match="placeholder"):
            config.load_job(path, config.load_config())

    @pytest.mark.parametrize("bad", ["not-a-uuid", "1234", "ABCDEF12-0000-4000-8000-000000000000"])
    def test_a_malformed_id_is_refused(self, home, bad):
        write_config(home)
        path = write_job(home, "bad", f'job_id: "{bad}"\npaths: [/d]\n')
        with pytest.raises(ConfigError, match="job_id"):
            config.load_job(path, config.load_config())

    def test_two_files_with_the_same_id_are_reported(self, home):
        write_config(home)
        write_job(home, "a", f'job_id: "{jid("x")}"\njob_name: a\npaths: [/d]\n')
        write_rsync_job(home, "b", f'job_id: "{jid("x")}"\njob_name: b\npairs: [{{source: /a, destination: /b}}]\n')
        _, errors = config.load_jobs(config.load_config())
        assert any(jid("x") in e and "more than one" in e and "job adopt" in e for e in errors)

    def test_renaming_a_job_keeps_its_id(self, home):
        write_config(home)
        path = write_job(home, "a", f'job_id: "{jid("x")}"\njob_name: old\npaths: [/d]\n')
        cfg = config.load_config()
        before = config.load_job(path, cfg)
        path.write_text(path.read_text().replace("job_name: old", "job_name: new"))
        after = config.load_job(path, cfg)
        assert (before.job_id, before.name, after.job_id, after.name) == (jid("x"), "old", jid("x"), "new")

    def test_one_broken_file_does_not_hide_the_others(self, home):
        write_config(home)
        write_job(home, "good", "paths: [/d]\n")
        write_job(home, "bad", "paths: []\n")
        jobs, errors = config.load_jobs(config.load_config())
        assert [j.name for j in jobs] == ["good"] and len(errors) == 1 and "bad.yaml" in errors[0]

    def test_duplicate_job_names_are_reported(self, home):
        write_config(home)
        write_job(home, "a", 'job_name: same\npaths: [/d]\n')
        write_job(home, "b", 'job_name: same\npaths: [/d]\n')
        _, errors = config.load_jobs(config.load_config())
        assert any("same" in e and "more than one" in e for e in errors)

    def test_both_types_load_side_by_side(self, home):
        write_config(home)
        write_job(home, "r", "paths: [/d]\n")
        write_rsync_job(home, "s")
        jobs, errors = config.load_jobs(config.load_config())
        assert not errors and sorted(j.type for j in jobs) == ["restic", "rsync"]
