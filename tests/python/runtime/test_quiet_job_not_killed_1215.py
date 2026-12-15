"""A quiet job the agent checks on is reported stuck, not killed at the same
moment (live 12-15: a 12-minute silent rollout was killed at 600 s and the
agent started it again from zero)."""
from aiforge_core.runtime import cmd_idle


def test_job_kill_waits_for_the_job_wait_cap(monkeypatch):
    monkeypatch.delenv("AIFORGE_CHAT_JOB_WAIT_MAX_S", raising=False)
    assert cmd_idle.job_idle_kill_s(600) == 7200
    monkeypatch.setenv("AIFORGE_CHAT_JOB_WAIT_MAX_S", "900")
    assert cmd_idle.job_idle_kill_s(600) == 900
    assert cmd_idle.job_idle_kill_s(1200) == 1200   # never below the report point
    assert cmd_idle.job_idle_kill_s(0) == 0         # 0 = never, kept


class _Clock:
    def __init__(self, quiet, idle=600.0):
        self.idle_s, self._q = idle, quiet
    def quiet_for(self):
        return self._q


class _Spool:
    def __init__(self, text):
        import tempfile
        self.out = tempfile.TemporaryFile()
        self.out.write(text.encode()); self.out.flush()


def test_silence_alone_is_killed_only_at_the_cap(monkeypatch):
    from aiforge_core.runtime import bg_commands
    monkeypatch.delenv("AIFORGE_CHAT_JOB_WAIT_MAX_S", raising=False)
    quiet = _Spool("deploying...\n")
    assert not bg_commands._hung(_Clock(615), quiet)     # the 12-15 rollout lives
    assert not bg_commands._hung(_Clock(3600), quiet)
    assert bg_commands._hung(_Clock(7200), quiet)


def test_a_job_at_a_prompt_is_still_killed_at_the_idle_limit():
    from aiforge_core.runtime import bg_commands
    assert bg_commands._hung(_Clock(615), _Spool("Do you want to continue? [y/N] "))
