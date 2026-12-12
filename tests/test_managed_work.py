import asyncio

from inkbox_plugin.managed_work import DeliveryWork, adopt, replace, scope, spawn


def test_debounce_replacement_settles_all_inputs_from_the_merged_turn():
    async def scenario():
        gate = asyncio.Event()
        first, second = DeliveryWork(), DeliveryWork()
        with scope((first,)):
            timer = spawn(gate.wait())
        first.seal()
        with scope((second,)):
            merged = replace(gate.wait(), timer)
        second.seal()
        await asyncio.sleep(0)
        assert not first.done.done() and not second.done.done()
        gate.set()
        await merged
        assert await first.done is True and await second.done is True
    asyncio.run(scenario())


def test_immediate_flush_adopts_timer_without_false_failure():
    async def scenario():
        work = DeliveryWork()
        with scope((work,)):
            timer = spawn(asyncio.Event().wait())
        work.seal()
        with adopt(timer):
            timer.cancel()
            await asyncio.sleep(0)
            assert not work.done.done()
        assert await work.done is True
    asyncio.run(scenario())


def test_actual_turn_cancellation_remains_uncertain():
    async def scenario():
        work = DeliveryWork()
        with scope((work,)):
            task = spawn(asyncio.Event().wait())
        work.seal()
        task.cancel()
        assert await work.done is False
    asyncio.run(scenario())


def test_model_failure_maps_only_definite_provider_refusals():
    import pytest
    from inkbox_plugin.managed_work import DeliveryFailed, model_failure

    def failed(reason):
        return {'failed': True, 'failure_reason': reason}

    assert model_failure(failed('billing')) == 'model_quota_exceeded'
    assert model_failure(failed('auth_permanent')) == 'model_auth_failed'
    assert model_failure(failed('model_not_found')) == 'model_auth_failed'
    assert model_failure(failed('rate_limit')) == 'model_unavailable'
    assert model_failure(failed('overloaded')) == 'model_unavailable'
    assert model_failure(failed('server_error')) == 'model_unavailable'
    assert model_failure(failed('timeout')) is None
    assert model_failure(failed('context_overflow')) is None
    assert model_failure({'failure_reason': 'billing'}) is None
    assert model_failure(None) is None
    with pytest.raises(ValueError):
        DeliveryFailed('unlisted_code')


def test_classified_failure_is_not_uncertain():
    from inkbox_plugin.managed_work import DeliveryFailed

    async def scenario():
        work = DeliveryWork()
        async def failed():
            raise DeliveryFailed('model_unavailable')
        with scope((work,)):
            task = spawn(failed())
        work.seal()
        await asyncio.gather(task, return_exceptions=True)
        assert await work.done is False
        assert (work.rejection, work.uncertain) == ('model_unavailable', False)
    asyncio.run(scenario())


def test_failed_part_records_admission_and_a_scrubbed_error():
    from inkbox_plugin.managed_work import describe

    async def scenario():
        before, after = DeliveryWork(), DeliveryWork()
        async def failed():
            raise ValueError("no route for 'hello there' from +1 (555) 555-0100 at https://example.test/x "
                             + 'sample@example.com ' + 'a' * 40)
        with scope((before,)):
            first = spawn(failed(), admitted=lambda: False)
        with scope((after,)):
            second = spawn(failed())
        before.seal()
        after.seal()
        await asyncio.gather(first, second, return_exceptions=True)
        assert await before.done is False and await after.done is False
        assert (before.admitted, after.admitted) == (False, True)
        error = before.error
        assert error['type'] == 'ValueError' and error['frame'].startswith('test_managed_work.py:')
        for secret in ('hello', '555', 'example', 'aaaa'):
            assert secret not in error['message']
        assert error['message'].startswith('no route for <redacted>')
        try:
            raise RuntimeError('x ' * 500)
        except RuntimeError as long:
            assert len(describe(long)['message']) == 200
    asyncio.run(scenario())


def test_batch_admission_counts_once_any_part_is_admitted():
    async def scenario():
        work = DeliveryWork()
        async def failed():
            raise RuntimeError('failed')
        with scope((work,)):
            tasks = [spawn(failed(), admitted=lambda: False), spawn(asyncio.sleep(0), admitted=lambda: True)]
        work.seal()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert await work.done is False
        assert work.admitted and work.uncertain and work.spawned == 2
    asyncio.run(scenario())


def test_account_refusal_without_a_mapped_reason_keeps_a_coarse_code():
    from inkbox_plugin.managed_work import model_failure

    def failed(reason, error):
        return {'failed': True, 'failure_reason': reason, 'error': error}

    key = "Error code: 401 - {'error': {'code': 'model_key_invalid', 'reason': 'customer_model_key_rejected'}}"
    capacity = "Error code: 409 - {'error': {'message': 'model capacity reserved: model_capacity_reserved'}}"
    assert model_failure(failed('unknown', key)) == 'model_auth_failed'
    assert model_failure(failed('unknown', capacity)) == 'model_quota_exceeded'
    assert model_failure(failed('unknown', 'payment required: customer_credits_exhausted')) == 'model_quota_exceeded'
    assert model_failure(failed('rate_limit', capacity)) == 'model_unavailable'
    assert model_failure(failed('unknown', 'payment required: some_new_reason')) is None
