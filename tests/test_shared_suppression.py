import asyncio

import httpx
import pytest

from backend.compliance import shared_suppression
from backend.compliance.compliance import ComplianceEngine
from backend.lib import db
from backend.lib.config import get_settings
from dialer import worker

SECRET = "p" * 48


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("SHARED_SUPPRESSION_URL", "https://rei.example.com")
    monkeypatch.setenv("SHARED_SUPPRESSION_SECRET", SECRET)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _respond(monkeypatch, handler):
    calls = []

    def post(url, json, headers, timeout, follow_redirects):
        calls.append({"url": url, "json": json, "headers": headers})
        return handler(url, json)

    monkeypatch.setattr(httpx, "post", post)
    return calls


def _ok(body):
    return httpx.Response(200, json=body, request=httpx.Request("POST", "https://rei.example.com"))


class TestTheOffSwitch:
    def test_outbound_is_off_by_default(self, monkeypatch, fresh_settings):
        monkeypatch.delenv("OUTBOUND_ENABLED", raising=False)
        assert get_settings().outbound_enabled is False

    def test_the_dialer_does_not_even_fetch_leads_when_off(self, monkeypatch, fresh_settings):
        monkeypatch.delenv("OUTBOUND_ENABLED", raising=False)
        monkeypatch.setattr(worker, "_fetch_due_leads", lambda: pytest.fail("leads fetched while outbound is off"))
        result = worker._run_once_inner()
        assert result["skipped_reason"] == "outbound_disabled"
        assert result["placed"] == 0

    def test_a_direct_call_is_refused_when_off(self, monkeypatch, fresh_settings):
        from backend.voice.outbound import place_outbound_call

        monkeypatch.delenv("OUTBOUND_ENABLED", raising=False)
        def refuse(lead_id):
            pytest.fail("lead read while outbound is off")

        monkeypatch.setattr(db, "get_lead_with_property", refuse)
        assert place_outbound_call("lead-1") == {"success": False, "reason": "outbound_disabled"}

    def test_the_dialer_skips_the_run_when_the_shared_sync_fails(self, monkeypatch, fresh_settings):
        monkeypatch.setenv("OUTBOUND_ENABLED", "true")
        get_settings.cache_clear()

        def broken():
            raise shared_suppression.SharedSuppressionUnavailable("REI down")

        monkeypatch.setattr(shared_suppression, "sync_local_suppressions", broken)
        monkeypatch.setattr(worker, "_fetch_due_leads", lambda: pytest.fail("leads fetched after a failed sync"))
        result = worker._run_once_inner()
        assert result["skipped_reason"] == "shared_suppression_sync_failed"

    def test_the_dialer_syncs_before_dialing(self, monkeypatch, fresh_settings):
        monkeypatch.setenv("OUTBOUND_ENABLED", "true")
        get_settings.cache_clear()
        order = []
        monkeypatch.setattr(shared_suppression, "sync_local_suppressions", lambda: order.append("sync") or 0)
        monkeypatch.setattr(worker, "_fetch_due_leads", lambda: order.append("fetch") or [])
        worker._run_once_inner()
        assert order == ["sync", "fetch"]


class TestTheSharedCheck:
    def test_unconfigured_is_unavailable_not_clear(self, monkeypatch, fresh_settings):
        monkeypatch.delenv("SHARED_SUPPRESSION_URL", raising=False)
        with pytest.raises(shared_suppression.SharedSuppressionUnavailable):
            shared_suppression.is_suppressed(["+12095550101"])

    @pytest.mark.parametrize("url", ["http://rei.example.com", "https://rei.example.com/api", "https://user:pw@rei.example.com"])
    def test_only_a_bare_https_origin_is_accepted(self, monkeypatch, url):
        monkeypatch.setenv("SHARED_SUPPRESSION_URL", url)
        monkeypatch.setenv("SHARED_SUPPRESSION_SECRET", SECRET)
        get_settings.cache_clear()
        with pytest.raises(shared_suppression.SharedSuppressionUnavailable):
            shared_suppression.is_suppressed(["+12095550101"])
        get_settings.cache_clear()

    def test_a_short_secret_is_refused(self, monkeypatch, configured):
        monkeypatch.setenv("SHARED_SUPPRESSION_SECRET", "short")
        get_settings.cache_clear()
        with pytest.raises(shared_suppression.SharedSuppressionUnavailable):
            shared_suppression.is_suppressed(["+12095550101"])

    def test_numbers_are_normalized_and_the_secret_is_sent(self, monkeypatch, configured):
        calls = _respond(monkeypatch, lambda url, body: _ok({"suppressed": False}))
        assert shared_suppression.is_suppressed(["(209) 555-0101", None, "2095550101"]) is False
        assert calls[0]["url"] == "https://rei.example.com/api/suppression/check"
        assert calls[0]["json"] == {"phones": ["+12095550101"]}
        assert calls[0]["headers"] == {"x-shared-suppression-secret": SECRET}

    def test_a_listed_number_is_suppressed(self, monkeypatch, configured):
        _respond(monkeypatch, lambda url, body: _ok({"suppressed": True}))
        assert shared_suppression.is_suppressed(["+12095550101"]) is True

    @pytest.mark.parametrize(
        "status,body",
        [(503, {"detail": "down"}), (401, {}), (200, {}), (200, {"suppressed": "no"}), (200, [1])],
    )
    def test_anything_but_a_clear_answer_is_unavailable(self, monkeypatch, configured, status, body):
        def reply(url, payload):
            return httpx.Response(status, json=body, request=httpx.Request("POST", url))

        _respond(monkeypatch, reply)
        with pytest.raises(shared_suppression.SharedSuppressionUnavailable):
            shared_suppression.is_suppressed(["+12095550101"])

    def test_a_network_failure_is_unavailable(self, monkeypatch, configured):
        def fail(url, body):
            raise httpx.ConnectTimeout("timeout")

        _respond(monkeypatch, fail)
        with pytest.raises(shared_suppression.SharedSuppressionUnavailable):
            shared_suppression.is_suppressed(["+12095550101"])


class TestComplianceUsesTheSharedList:
    def _clean_lead(self, monkeypatch):
        lead = {"owner_phone": "+12095550101", "owner_phone_2": None, "opted_out": False, "dnc_blocked": False}
        monkeypatch.setattr(db, "get_lead_with_property", lambda lead_id: {"id": lead_id, **lead})
        monkeypatch.setattr(db, "is_on_dnc_list", lambda phone: False)
        monkeypatch.setattr("backend.compliance.compliance.is_calling_hours_for_phone", lambda phone: True)

    @pytest.mark.parametrize("check", ["check_call_allowed", "check_sms_allowed"])
    def test_a_number_suppressed_in_rei_blocks_sophia(self, monkeypatch, check):
        self._clean_lead(monkeypatch)
        monkeypatch.setattr(shared_suppression, "is_suppressed", lambda phones: True)
        result = getattr(ComplianceEngine(), check)("lead-1")
        assert (result.allowed, result.reason) == (False, "shared_dnc_match")

    @pytest.mark.parametrize("check", ["check_call_allowed", "check_sms_allowed"])
    def test_an_unreachable_shared_list_blocks_sophia(self, monkeypatch, check):
        self._clean_lead(monkeypatch)

        def down(phones):
            raise shared_suppression.SharedSuppressionUnavailable("REI down")

        monkeypatch.setattr(shared_suppression, "is_suppressed", down)
        result = getattr(ComplianceEngine(), check)("lead-1")
        assert (result.allowed, result.reason) == (False, "check_failed_blocking")


class TestOptOutsReachTheSharedList:
    def test_record_sends_batches_of_one_hundred(self, monkeypatch, configured):
        calls = _respond(monkeypatch, lambda url, body: _ok({"recorded": len(body["phones"]), "added": 1}))
        phones = [f"+1209555{index:04d}" for index in range(150)]
        assert shared_suppression.record(phones, "sync") == 2
        assert [len(call["json"]["phones"]) for call in calls] == [100, 50]
        assert calls[0]["json"]["source"] == "sophia-agent"

    def test_a_partial_acknowledgement_is_a_failure(self, monkeypatch, configured):
        _respond(monkeypatch, lambda url, body: _ok({"recorded": 0, "added": 0}))
        with pytest.raises(shared_suppression.SharedSuppressionUnavailable):
            shared_suppression.record(["+12095550101"], "sync")

    def test_sync_pushes_every_locally_suppressed_number(self, monkeypatch, configured):
        monkeypatch.setattr(db, "list_suppressed_phones", lambda: ["+12095550101", "2095550102", "garbage"])
        calls = _respond(monkeypatch, lambda url, body: _ok({"recorded": len(body["phones"]), "added": 2}))
        assert shared_suppression.sync_local_suppressions() == 2
        assert calls[0]["json"]["phones"] == ["+12095550101", "+12095550102"]

    def test_a_voice_stop_is_pushed_even_when_the_local_write_fails(self, monkeypatch):
        from backend.voice import opt_out

        def local_down(lead_id, phone):
            raise ConnectionError("local db down")

        pushed = []
        monkeypatch.setattr(db, "suppress_voice_contact", local_down)
        def push(phones, reason):
            pushed.append((phones, reason))
            return True

        monkeypatch.setattr(shared_suppression, "record_best_effort", push)
        message = asyncio.run(opt_out.persist_stop({"caller_phone": "+12095550101", "lead_id": "lead-1"}))
        assert pushed == [(["+12095550101"], "verbal_stop_request")]
        assert "removed from our contact list" in message

    def test_a_voice_stop_admits_failure_when_both_writes_fail(self, monkeypatch):
        from backend.voice import opt_out

        monkeypatch.setattr(db, "suppress_voice_contact", lambda lead_id, phone: False)
        monkeypatch.setattr(shared_suppression, "record_best_effort", lambda phones, reason: False)
        message = asyncio.run(opt_out.persist_stop({"caller_phone": "+12095550101", "lead_id": "lead-1"}))
        assert "couldn't confirm" in message

    @pytest.mark.parametrize("known", [True, False])
    def test_a_texted_stop_is_pushed(self, monkeypatch, known):
        from backend.alerts import sms
        from backend.scout import intake

        pushed = []
        monkeypatch.setattr(intake, "find_existing_lead", lambda phone: {"id": "lead-1"} if known else None)
        monkeypatch.setattr(db, "insert_sms_message", lambda *args, **kwargs: None)
        monkeypatch.setattr(db, "update_lead_fields", lambda *args: None)
        monkeypatch.setattr(db, "add_to_dnc_list", lambda *args: None)
        def push(phones, reason):
            pushed.append(phones)
            return True

        monkeypatch.setattr(shared_suppression, "record_best_effort", push)
        sms.handle_inbound_sms("+12095550101", "STOP")
        assert pushed == [["+12095550101"]]
