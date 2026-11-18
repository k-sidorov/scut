"""Which Slurm limit applies: the first level of the hierarchy that defines it.

DelftBlue's are real (tests/fixtures/qos/delftblue.*, see its README); the
rest are small synthetic cases, one per rule of `scut.limits`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scut import limits
from scut.limits import AccountLimits, Association, Partition, Qos

FIXTURES = Path(__file__).parent / "fixtures" / "qos"


def delftblue(account: str, qos: str | None = None) -> limits.Limits:
    def read(kind: str) -> str:
        return (FIXTURES / f"delftblue.{kind}").read_text()

    (partition,) = limits.parse_partitions(read("partition"))
    return limits.resolve(
        limits.parse_qos(read("qos")),
        limits.parse_associations(read("assoc")),
        limits.parse_account_limits(read("limits")),
        partition,
        account=account,
        configured_qos=qos,
    )


def test_delftblue_research_account():
    """Job QOS normal sets 10000 submitted, which overrides the association's
    1000, as Slurm takes it: campaigns of over 10000 tasks have run there.
    normal sets no MaxJobsPU or MaxWall, so those come from the association."""
    got = delftblue("research-eemcs-st")
    assert got.job_qos.name == "normal"
    assert (got.submit.value, got.submit.level) == (10000, "job QOS normal")
    assert got.submit.overrides == ("association research-eemcs-st 1000",)
    assert (got.running.value, got.running.level) == (64, "association research-eemcs-st")
    assert (got.wall.shown, got.wall.level) == ("5-00:00:00", "association research-eemcs-st")
    assert limits.warnings(got, "research-eemcs-st", time_limit_minutes=40) == []


def test_delftblue_innovation_account():
    got = delftblue("innovation")
    assert got.submit.value == 10000
    assert (got.running.value, got.wall.shown) == (1, "1-00:00:00")
    (slow,) = limits.warnings(got, "innovation", time_limit_minutes=40)
    assert "runs 1 task at a time" in slow
    assert "submitted at most" not in slow
    assert "request a project or research account" in slow


def test_a_wall_past_the_limit_is_rejected_under_deny_on_limit():
    got = delftblue("research-eemcs-st")
    (wall,) = limits.warnings(got, "research-eemcs-st", time_limit_minutes=6 * 24 * 60)
    assert "5-00:00:00" in wall
    assert "sbatch will reject them (DenyOnLimit)" in wall


def test_a_qos_that_requires_a_reservation_is_never_inferred():
    """DelftBlue's `reservation` works only with --reservation."""
    qos = {q.name: q for q in limits.parse_qos((FIXTURES / "delftblue.qos").read_text())}
    only_res = [Association("a", "reservation", "reservation")]
    assert limits.job_qos(only_res, "a", None, qos).name is None
    both = [Association("a", "normal,reservation", "")]
    assert limits.job_qos(both, "a", None, qos).allowed == ("normal",)


def test_naming_a_reservation_qos_is_warned_about():
    got = delftblue("research-eemcs-st", qos="reservation")
    assert any("requires a reservation" in w for w in limits.warnings(got, None, None))


def q(name: str, flags: str = "", submit: str = "", jobs: str = "", wall: str = "") -> Qos:
    return Qos(name, flags, submit, jobs, "", wall)


ASSOC = [Association("a", "normal", "normal")]


def test_a_partition_qos_comes_first():
    got = limits.resolve(
        [q("normal", submit="1000"), q("part", submit="50")],
        ASSOC,
        [],
        Partition("p", "part", "", default=True),
        account="a",
        configured_qos=None,
    )
    assert (got.submit.value, got.submit.level) == (50, "partition QOS part")
    assert got.submit.overrides == ("job QOS normal 1000",)


def test_over_part_qos_puts_the_job_qos_first():
    got = limits.resolve(
        [q("normal", flags="OverPartQOS", submit="1000"), q("part", submit="50")],
        ASSOC,
        [],
        Partition("p", "part", "", default=True),
        account="a",
        configured_qos=None,
    )
    assert (got.submit.value, got.submit.level) == (1000, "job QOS normal")


@pytest.mark.parametrize(
    ("flags", "expected"),
    [("", "partition p MaxTime"), ("PartitionTimeLimit", "job QOS normal")],
)
def test_partition_max_time_caps_the_wall_unless_exempt(flags, expected):
    got = limits.resolve(
        [q("normal", flags=flags, wall="2-00:00:00")],
        ASSOC,
        [],
        Partition("p", "", "1-00:00:00", default=True),
        account="a",
        configured_qos=None,
    )
    assert got.wall.level == expected


def test_an_unknown_job_qos_takes_the_most_conservative_allowed():
    got = limits.resolve(
        [q("fast", submit="100"), q("slow", submit="20")],
        [Association("a", "fast,slow", "")],
        [],
        None,
        account="a",
        configured_qos=None,
    )
    assert got.job_qos.name is None
    assert got.submit.value == 20
    assert "most conservative" in got.submit.level


def test_only_the_campaigns_account_counts():
    assoc = [Association("a", "normal", ""), Association("b", "big", "")]
    rows = [AccountLimits("a", "4", "", "", ""), AccountLimits("b", "400", "", "", "")]
    got = limits.resolve(
        [q("normal", submit="10"), q("big", submit="999")],
        assoc,
        rows,
        None,
        account="a",
        configured_qos=None,
    )
    assert (got.submit.value, got.running.value) == (10, 4)


def test_without_associations_the_first_qos_that_sets_one():
    """Nothing says which QOS applies: the rule scut always had."""
    got = limits.resolve(
        [q("gpu"), q("normal", submit="500"), q("long", submit="50")],
        [],
        [],
        None,
        account="a",
        configured_qos=None,
    )
    assert (got.submit.value, got.submit.level) == (500, limits.FIRST_QOS)


def test_partitions_parse_from_scontrol():
    text = (
        "PartitionName=compute-p2\n   AllowGroups=ALL Default=YES QoS=N/A\n"
        "   MaxTime=5-00:00:00 State=UP\n\nPartitionName=short\n   QoS=sq MaxTime=UNLIMITED\n"
    )
    assert limits.parse_partitions(text) == [
        Partition("compute-p2", "", "5-00:00:00", default=True),
        Partition("short", "sq", "", default=False),
    ]


def test_partitions_parse_who_may_run_there():
    # PENDING: shaped like M3's output, not copied from it; replace with the
    # raw outputs of Jip's next `scut doctor --json` (Machine.replaying, #76).
    text = (
        "PartitionName=fitc AllowGroups=ALL AllowAccounts=co33,jy32 AllowQos=fitcq\n"
        "PartitionName=peach AllowGroups=peach DenyAccounts=x DenyQos=normal\n"
    )
    fitc, peach = limits.parse_partitions(text)
    assert (fitc.allow_accounts, fitc.allow_qos, fitc.allow_groups) == ("co33,jy32", "fitcq", "ALL")
    assert (peach.allow_groups, peach.deny_accounts, peach.deny_qos) == ("peach", "x", "normal")


def _assoc(account: str, qos: str) -> limits.Association:
    return limits.Association(account, qos, "")


@pytest.mark.parametrize(
    ("partition", "admitted"),
    [
        (Partition("p", "", "", False), True),
        # An allowed account, and one of its QOS allowed.
        (Partition("p", "", "", False, allow_accounts="co33", allow_qos="fitcq"), True),
        # The account is allowed, but none of its QOS is (jy32 has no fitcq).
        (Partition("p", "", "", False, allow_accounts="jy32", allow_qos="fitcq"), False),
        (Partition("p", "", "", False, allow_accounts="other"), False),
        (Partition("p", "", "", False, deny_accounts="co33,jy32"), False),
        (Partition("p", "", "", False, deny_qos="normal,fitcq,shortq"), False),
        (Partition("p", "", "", False, allow_groups="genomics"), False),
        (Partition("p", "", "", False, allow_groups="genomics,staff"), True),
    ],
)
def test_a_partition_admits_whom_its_allow_and_deny_lists_say(partition, admitted):
    mine = [_assoc("co33", "fitcq,normal"), _assoc("jy32", "normal,shortq")]
    assert partition.admits(mine, {"staff"}) is admitted


def test_a_partition_admits_when_there_is_nothing_to_judge_by():
    closed = Partition("p", "", "", False, allow_accounts="other", allow_groups="g")
    # No associations and no groups known: not hidden on a guess.
    assert closed.admits([], set())


@pytest.mark.parametrize(
    ("text", "minutes"),
    [
        ("40", 40),
        ("1-00:00:00", 1440),
        ("5-00:00:00", 7200),
        ("02:30:00", 150),
        ("2-12", 3600),
        ("30:00", 30),
        ("", None),
        ("UNLIMITED", None),
    ],
)
def test_slurm_durations(text, minutes):
    assert limits.slurm_minutes(text) == minutes
