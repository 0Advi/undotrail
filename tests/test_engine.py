"""What happens to a call, for each way in which things go wrong."""

from __future__ import annotations

import asyncio

import pytest
from conftest import RULE

from undotrail.engine import Engine, fingerprint
from undotrail.journal import Journal
from undotrail.policy import PolicyError

PAY = {"charge": "c1", "amount": 5}


async def test_a_call_runs_once_and_a_repeat_gets_the_saved_answer(bank, make):
    async with make() as e:
        first = await e.write("bank", "refund", PAY)
        second = await e.write("bank", "refund", dict(reversed(PAY.items())))
    assert (first.action.state, first.repeat, second.repeat) == ("done", False, True)
    assert second.action.result == first.action.result
    assert bank.calls == 1
    assert bank.refunds[1]["note"] == first.action.marker


async def test_again_repeats_on_purpose_but_only_once(bank, make):
    async with make() as e:
        await e.write("bank", "refund", PAY)
        await e.write("bank", "refund", PAY, again="customer paid twice")
        await e.write("bank", "refund", PAY, again="customer paid twice")
    assert len(bank.refunds) == 2


async def test_a_repeat_is_allowed_after_the_window(bank, make):
    async with make(window=0) as e:
        await e.write("bank", "refund", PAY)
        await asyncio.sleep(0.01)
        await e.write("bank", "refund", PAY)
    assert len(bank.refunds) == 2


async def test_identity_ignores_reworded_arguments(bank, make):
    async with make(rule={"identity": ["charge", "amount"]}) as e:
        await e.write("bank", "refund", PAY | {"note": "sorry"})
        out = await e.write("bank", "refund", PAY | {"note": "so sorry"})
    assert out.repeat
    assert len(bank.refunds) == 1


@pytest.mark.parametrize("fault", ["error_after", "hang_after", "odd_error_after", "crash_after"])
async def test_a_lost_answer_is_found_and_not_sent_again(bank, make, fault):
    bank.faults = [fault]
    async with make() as e:
        out = await e.write("bank", "refund", PAY)
    assert out.action.state == "done"
    assert out.action.value["id"] == 1
    assert bank.calls == 1


@pytest.mark.parametrize("fault", ["error_before", "hang_before", "crash_before"])
async def test_a_call_that_had_no_effect_is_sent_again(bank, make, fault):
    bank.faults = [fault]
    async with make() as e:
        out = await e.write("bank", "refund", PAY)
    assert (out.action.state, bank.calls, len(bank.refunds)) == ("done", 2, 1)


async def test_it_gives_up_after_the_retries(bank, make):
    bank.faults = ["error_before"] * 3
    async with make(retries=2) as e:
        out = await e.write("bank", "refund", PAY)
        assert (out.action.state, bank.calls) == ("failed", 3)
        assert (await e.write("bank", "refund", PAY)).action.state == "done"  # a failure blocks nothing


async def test_a_refusal_is_final_and_not_repeated(bank, make):
    bank.faults = ["reject"]
    async with make() as e:
        out = await e.write("bank", "refund", PAY)
    assert (out.action.state, bank.calls) == ("failed", 1)


async def test_without_a_way_to_look_it_stops_and_asks(bank, make):
    bank.faults = ["error_after"]
    async with make(rule={}) as e:
        out = await e.write("bank", "refund", PAY)
        assert out.action.state == "unknown"
        assert (await e.write("bank", "refund", PAY)).action.state == "unknown"
        assert bank.calls == 1
        e.journal.decide(out.action, "happened")
        assert (await e.write("bank", "refund", PAY)).action.state == "done"
    assert bank.calls == 1


async def test_a_tool_that_crashed_is_not_taken_for_a_refusal(bank, make):
    bank.faults = ["crash_after"]
    async with make(rule={}) as e:
        assert (await e.write("bank", "refund", PAY)).action.state == "unknown"


async def test_a_person_can_say_that_nothing_happened(bank, make):
    bank.faults = ["error_before"]
    async with make(rule={}) as e:
        out = await e.write("bank", "refund", PAY)
        e.journal.decide(out.action, "nothing")
        assert (await e.write("bank", "refund", PAY)).action.state == "done"
    assert len(bank.refunds) == 1


async def test_a_look_that_fails_is_not_taken_for_absent(bank, make):
    bank.faults = ["error_after"]
    bank.look_faults = ["down"] * 3
    async with make() as e:
        out = await e.write("bank", "refund", PAY)
        assert (out.action.state, bank.calls) == ("unknown", 1)
        # The next call looks again, and now it works.
        out = await e.write("bank", "refund", PAY)
        assert (out.action.state, out.repeat, bank.calls) == ("done", True, 1)


async def test_an_unknown_that_had_no_effect_is_sent_by_the_next_call(bank, make):
    bank.faults = ["error_before"]
    bank.look_faults = ["down"] * 3
    async with make() as e:
        assert (await e.write("bank", "refund", PAY)).action.state == "unknown"
        out = await e.write("bank", "refund", PAY)
    assert (out.action.state, len(bank.refunds)) == ("done", 1)


async def test_a_key_that_the_model_makes_up_does_not_hide_a_repeat(bank, make):
    async with make(tools={"bank.keyed_refund": {"ignore": ["key"]}}) as e:
        await e.write("bank", "keyed_refund", PAY | {"key": "k-1"})
        assert (await e.write("bank", "keyed_refund", PAY | {"key": "k-2"})).repeat
    async with make(tools={"bank.keyed_refund": KEYED}) as e:
        await e.write("bank", "keyed_refund", {"charge": "c2", "amount": 1, "key": "k-1"})
        assert (await e.write("bank", "keyed_refund", {"charge": "c2", "amount": 1, "key": "k-2"})).repeat
    assert len(bank.refunds) == 2


async def test_an_optional_text_field_carries_the_marker(bank, make):
    async with make(rule=RULE | {"send": {"note": "{{args.note?}} {{marker}}"}, "verify": None}) as e:
        a = await e.write("bank", "refund", PAY)
        b = await e.write("bank", "refund", PAY | {"note": "sorry"})
    assert bank.refunds[1]["note"] == f" {a.action.marker}"
    assert bank.refunds[2]["note"] == f"sorry {b.action.marker}"


KEYED = {"send": {"key": "{{key}}"}}


async def test_with_a_key_it_is_simply_sent_again(bank, make):
    bank.faults = ["error_after"]
    async with make(tools={"bank.keyed_refund": KEYED}) as e:
        out = await e.write("bank", "keyed_refund", PAY)
    assert (out.action.state, bank.calls, len(bank.refunds)) == ("done", 2, 1)


async def test_a_refusal_after_an_unclear_try_is_not_a_failure(bank, make):
    """The first try may have worked, and may be the very reason for the refusal."""
    bank.faults = ["error_after", "duplicate_key"]
    async with make(tools={"bank.keyed_refund": KEYED}) as e:
        out = await e.write("bank", "keyed_refund", PAY)
    assert out.action.state == "unknown"
    assert len(bank.refunds) == 1


async def test_identical_calls_at_once_run_once(bank, make):
    bank.delay = 0.05
    async with make(timeout=10) as e:
        outs = await asyncio.gather(*(e.write("bank", "refund", PAY) for _ in range(8)))
    assert bank.calls == 1
    assert {o.action.state for o in outs} == {"done"}
    assert sum(not o.repeat for o in outs) == 1


async def test_two_gateways_with_one_journal_run_it_once(bank, make, journal):
    bank.delay = 0.05
    async with make() as a, make() as b:
        b.journal = Journal(journal.path)
        await asyncio.gather(a.write("bank", "refund", PAY), b.write("bank", "refund", PAY))
        b.journal.renew(b.owner, 1)
    assert bank.calls == 1


async def test_an_agent_that_hangs_up_does_not_lose_the_record(bank, make):
    bank.delay = 0.1
    async with make() as e:
        call = asyncio.create_task(e.write("bank", "refund", PAY))
        await asyncio.sleep(0.05)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        out = await e.write("bank", "refund", PAY)
    assert (out.action.state, out.repeat, bank.calls) == ("done", True, 1)


async def test_a_rule_that_does_not_fit_sends_nothing(bank, make):
    async with make(rule={"send": {"note": "{{args.nope}}"}}) as e:
        out = await e.write("bank", "refund", PAY)
    assert (out.action.state, bank.calls) == ("failed", 0)


async def test_hidden_arguments_are_not_written_down(bank, make, journal):
    async with make(rule={"redact": ["note"]}) as e:
        out = await e.write("bank", "refund", PAY | {"note": "s3cret"})
    assert bank.refunds[1]["note"] == "s3cret"
    assert out.action.args["note"] == "[hidden]"
    assert "s3cret" not in str(journal.get(out.action.id).args)


# -- proving a rule before believing it --

UNPROVEN = RULE | {"verify": RULE["verify"] | {"trust": False}}


async def quiet(e):
    while e._tasks:  # noqa: ASYNC110
        await asyncio.sleep(0.01)


async def test_absent_counts_only_after_the_rule_has_found_something(bank, make):
    bank.faults = ["error_before"]
    async with make(rule=UNPROVEN) as e:
        out = await e.write("bank", "refund", PAY)
        assert (out.action.state, bank.calls) == ("unknown", 1)  # is it absent, or is the rule wrong?
        await e.write("bank", "refund", PAY | {"amount": 6})  # this works, and proves the rule
        await quiet(e)
        bank.faults = ["error_before"]
        out = await e.write("bank", "refund", PAY | {"amount": 7})
        assert (out.action.state, bank.calls) == ("done", 4)


async def test_finding_our_mark_is_proof_enough(bank, make):
    bank.faults = ["error_after"]
    async with make(rule=UNPROVEN) as e:
        assert (await e.write("bank", "refund", PAY)).action.state == "done"
        bank.faults = ["error_before"]
        assert (await e.write("bank", "refund", PAY | {"amount": 6})).action.state == "done"


async def test_a_wrong_rule_is_noticed_and_never_makes_us_send_twice(bank, make, caplog):
    wrong = UNPROVEN | {"verify": UNPROVEN["verify"] | {"match": {"nota": "{{marker}}"}}}
    async with make(rule=wrong) as e:
        await e.write("bank", "refund", PAY)
        await quiet(e)
        assert "doesn't work" in caplog.text
        bank.faults = ["error_after"]
        out = await e.write("bank", "refund", PAY | {"amount": 6})
    assert (out.action.state, len(bank.refunds)) == ("unknown", 2)


async def test_somebody_elses_refund_is_not_taken_for_ours(bank, make):
    """Comparing the amount only: an older refund of 5 is there already."""
    vague = {"verify": UNPROVEN["verify"] | {"match": {"amount": "{{args.amount}}"}}}
    bank._pay("c1", 5, "an older one")
    bank.faults = ["error_before"]
    async with make(rule=vague) as e:
        assert (await e.write("bank", "refund", PAY)).action.state == "unknown"
        bank.faults = ["error_after"]
        out = await e.write("bank", "refund", PAY | {"amount": 6})  # there was no refund of 6 before
    assert out.action.state == "done"


# -- one tool that does several things --


async def test_rules_by_argument(bank, make):
    rules = [{"when": {"amount": {"gt": 100}}, "approve": True}, {"when": {"amount": 1}, "kind": "read"}, RULE]
    async with make(rule=rules) as e:
        assert (await e.write("bank", "refund", PAY | {"amount": 101})).action.state == "waiting"
        assert (await e.write("bank", "refund", PAY | {"amount": "lots"})).action.state == "waiting"
        assert not e.is_write("bank", "refund", {"amount": 1})
        assert e.is_write("bank", "refund", PAY)
        assert e.is_write("bank", "refund")
        out = await e.write("bank", "refund", PAY)
    assert bank.refunds[1]["note"] == out.action.marker


# -- crashes --


def crashed(e: Engine, *, sent: bool, args: dict = PAY):
    """An action that a process left behind."""
    action, _ = e.journal.claim(
        run="old", server="bank", tool="refund", args=args, state="sending", owner="gone", window=None,
        fingerprint=fingerprint("bank", "refund", {k: v for k, v in args.items() if k != "note"}),
    )  # fmt: skip
    if sent:
        assert e.journal.move(action, "sending", owner="gone", sent=True)
    return e.journal.get(action.id)


async def test_recovery_finds_what_happened(bank, make):
    e = make()
    never, landed, lost = (
        crashed(e, sent=s, args=PAY | {"amount": n}) for n, s in ((1, False), (2, True), (3, True))
    )
    bank._pay("c1", 2, landed.marker)
    async with e:
        await e.recover()
    states = [e.journal.get(a.id).state for a in (never, landed, lost)]
    assert states == ["failed", "done", "failed"]
    assert bank.calls == 0  # recovery only looks


async def test_recovery_leaves_the_work_of_the_living_alone(bank, make):
    e = make()
    action = crashed(e, sent=True)
    e.journal.renew("gone", 30)
    async with e:
        await e.recover()
    assert e.journal.get(action.id).state == "sending"


async def test_a_call_after_a_crash_continues_safely(bank, make):
    e = make()
    action = crashed(e, sent=True)
    bank._pay("c1", 5, action.marker)
    async with e:
        out = await e.write("bank", "refund", PAY)
    assert (out.action.id, out.action.state, bank.calls) == (action.id, "done", 0)


async def test_a_late_answer_from_a_dead_process_changes_nothing(make):
    e = make()
    old = crashed(e, sent=True)
    assert e.journal.move(old, "sending", owner="someone else")
    assert not e.journal.move(old, "done", owner="gone")
    assert e.journal.get(old.id).state == "sending"


# -- approval --

ASK = RULE | {"approve": {"amount": {"gt": 100}}}


async def test_approval_only_when_the_rule_says_so(bank, make):
    async with make(rule=ASK) as e:
        assert (await e.write("bank", "refund", PAY)).action.state == "done"
        big = {"charge": "c1", "amount": 500}
        out = await e.write("bank", "refund", big)
        assert (out.action.state, bank.calls) == ("waiting", 1)
        e.journal.decide(out.action, "approve")
        out = await e.write("bank", "refund", big)
        assert (out.action.state, bank.calls) == ("done", 2)


async def test_a_no_stays_a_no(bank, make):
    async with make(rule={"approve": True}) as e:
        out = await e.write("bank", "refund", PAY)
        e.journal.decide(out.action, "deny")
        assert (await e.write("bank", "refund", PAY)).action.state == "denied"
    assert bank.calls == 0


async def test_what_cannot_be_judged_needs_a_person(bank, make):
    async with make(rule=ASK) as e:
        out = await e.write("bank", "refund", {"charge": "c1", "amount": "500"})
    assert out.action.state == "waiting"


async def test_a_waiting_call_goes_on_when_approved_in_time(bank, make):
    async with make(rule={"approve": True}, approval_wait=5) as e:
        call = asyncio.create_task(e.write("bank", "refund", PAY))
        await asyncio.sleep(0.05)
        e.journal.decide(e.journal.recent()[0], "approve")
        assert (await call).action.state == "done"


# -- undo --


async def test_undo_reverses_and_happens_once(bank, make):
    async with make() as e:
        done = (await e.write("bank", "refund", PAY)).action
        assert (await e.undo(done)).action.state == "done"
        assert bank.refunds == {}
        assert e.journal.get(done.id).state == "undone"
        with pytest.raises(PolicyError):
            await e.undo(e.journal.get(done.id))
        assert (await e.write("bank", "refund", PAY)).action.state == "done"  # and it may be done anew
    assert len(bank.refunds) == 1


async def test_undo_works_on_an_answer_that_was_found_by_looking(bank, make):
    bank.faults = ["error_after"]
    async with make() as e:
        done = (await e.write("bank", "refund", PAY)).action
        await e.undo(done)
    assert bank.refunds == {}


async def test_undo_all_goes_backwards_and_stops_at_a_problem(bank, make):
    async with make() as e:
        for n in (1, 2, 3):
            await e.write("bank", "refund", {"charge": "c1", "amount": n})
        bank.cancel_faults = ["ok", "reject"]
        report = await e.undo_all(e.journal.recent())
    assert [a.args["amount"] for a, _ in report] == [3, 2, 1]
    assert report[0][1] == "undone"
    assert "failed" in report[1][1]
    assert "not tried" in report[2][1]
    assert sorted(r["amount"] for r in bank.refunds.values()) == [1, 2]


async def test_what_cannot_be_undone_is_said(bank, make):
    async with make(rule={}) as e:
        await e.write("bank", "refund", PAY)
        report = await e.undo_all(e.journal.recent())
    assert "no undo rule" in report[0][1]


async def test_can_be_undone_is_only_said_if_it_can(bank, make):
    bank.faults = ["error_after"]
    async with make(rule={"undo": RULE["undo"]}) as e:
        out = await e.write("bank", "refund", PAY)
        e.journal.decide(out.action, "happened")  # but nobody knows its id
        assert "result.id" in e.why_not_undo(e.journal.get(out.action.id))


async def test_an_agent_needs_approval_to_undo_but_a_person_does_not(bank, make):
    async with make(tools={"bank.cancel_refund": {"approve": True}}) as e:
        done = (await e.write("bank", "refund", PAY)).action
        assert (await e.undo(done)).action.state == "waiting"
        assert len(bank.refunds) == 1
        assert (await e.undo(done, by_person=True)).action.state == "done"
    assert bank.refunds == {}


async def test_no_connection_means_not_sent(make, journal):
    e = make()
    e.upstreams["bank"].target = type(e.config.servers["bank"])(command="/does/not/exist")
    async with e:
        out = await e.write("bank", "refund", PAY)
    assert out.action.state == "failed"
    assert "can't connect" in out.action.note
