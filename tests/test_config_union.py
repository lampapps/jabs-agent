"""The job file is a union discriminated by `type`: each type accepts only its own keys."""

import pytest

from app import config
from app.config import ConfigError

from .conftest import jid, write_config

RESTIC = f'job_id: "{jid("u")}"\npaths: [/d]\n'
RSYNC = f'job_id: "{jid("u")}"\npairs: [{{source: /a, destination: /b}}]\n'


def load(home, text):
    write_config(home)
    path = home / "config" / "jobs" / "u.yaml"
    path.write_text(text, encoding="utf-8")
    return config.load_job(path, config.load_config())


def test_a_missing_type_is_an_error_that_says_so(home):
    with pytest.raises(ConfigError, match=r"`type` must be one of restic, rsync \(it is missing\)"):
        load(home, RESTIC)


@pytest.mark.parametrize("kind", ["borg", "Restic", "1"])
def test_an_unknown_type_is_an_error_that_names_it(home, kind):
    with pytest.raises(ConfigError, match=f"got '{kind}'"):
        load(home, f"type: {kind}\n" + RESTIC)


@pytest.mark.parametrize("key", ["paths: [/d]", "tags: [t]", "retention: {keep_daily: 1}",
                                 "restic_options: {limit_upload: 1}", "repo_path: /r", "prune_after_backup: true"])
def test_a_restic_key_in_an_rsync_job_is_rejected(home, key):
    with pytest.raises(ConfigError, match="Extra inputs are not permitted"):
        load(home, "type: rsync\n" + RSYNC + key + "\n")


@pytest.mark.parametrize("key", ["pairs: [{source: /a, destination: /b}]", "rsync_options: {delete: false}",
                                 "verify_after_sync: true", "stop_at: '04:00'"])
def test_an_rsync_key_in_a_restic_job_is_rejected(home, key):
    with pytest.raises(ConfigError, match="Extra inputs are not permitted"):
        load(home, "type: restic\n" + RESTIC + key + "\n")


def test_each_type_needs_its_own_required_key(home):
    with pytest.raises(ConfigError, match="paths"):
        load(home, f'type: restic\njob_id: "{jid("u")}"\n')
    with pytest.raises(ConfigError, match="pairs"):
        load(home, f'type: rsync\njob_id: "{jid("u")}"\n')


def test_a_job_running_as_a_user_cannot_use_a_remote(home):
    write_config(home, "remotes:\n  nas: {host: h, module: m}\n")
    path = home / "config" / "jobs" / "u.yaml"
    path.write_text(f'type: rsync\njob_id: "{jid("u")}"\nuser: root\n'
                    "pairs: [{source: 'nas:/a', destination: /b}]\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="cannot also set `user:`"):
        config.load_job(path, config.load_config())


def test_remotes_are_fine_without_a_user(home):
    write_config(home, "remotes:\n  nas: {host: h, module: m}\n")
    path = home / "config" / "jobs" / "u.yaml"
    path.write_text(f'type: rsync\njob_id: "{jid("u")}"\npairs: [{{source: "nas:/a", destination: /b}}]\n',
                    encoding="utf-8")
    assert config.load_job(path, config.load_config()).pairs[0].uses_remote()


def test_the_nil_job_id_is_refused_for_both_types(home):
    for text in (f'type: restic\njob_id: "{config.NIL_JOB_ID}"\npaths: [/d]\n',
                 f'type: rsync\njob_id: "{config.NIL_JOB_ID}"\npairs: [{{source: /a, destination: /b}}]\n'):
        with pytest.raises(ConfigError, match="placeholder"):
            load(home, text)


def test_the_shared_keys_work_in_both_types(home):
    shared = "max_duration: 60\nexclude: [x]\nschedules: [{cron: '0 3 * * *', enabled: true}]\n"
    for body in ("type: restic\n" + RESTIC, "type: rsync\n" + RSYNC):
        job = load(home, body + shared)
        assert job.max_duration == 60 and job.enabled_crons() == ["0 3 * * *"]
