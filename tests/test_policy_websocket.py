import json

import pytest
from pydantic import ValidationError

from saltbox_gateway.tmp_ws_proxy.router import _card_handlers, _list_handlers
from saltbox_gateway.tmp_ws_proxy.schemas import PolicyMinionModel, PolicyModel, TaskMinionModel, TaskModel
from saltbox_gateway.utils.secure_websocket import PubSubMessageHandler
from saltbox_sdk.db.mongo.schemas_base import PyObjectId
from saltbox_sdk.db.schemas_base import SYSTEM_SHORT_USER

OBJECT_ID = '1' * 24
PARENT_ID = '2' * 24
TIMES = {'created': '2026-01-01T00:00:00.000000Z', 'modified': '2026-01-01T00:00:00.000000Z'}


def object_data(status: str) -> dict:
    return {
        **TIMES,
        'id': OBJECT_ID,
        'source': {'type': 'system', 'id': None},
        'description': 'Test',
        'batch_size': 0,
        'max_jobs_count_at_same_time': 1,
        'max_retries': 1,
        'retry_delay': 10,
        'ttl_jobs': None,
        'ttl_task': None,
        'last_sync_dt': None,
        'last_started_dt': None,
        'status_data': {},
        'status_dt': None,
        'arg': None,
        'kwarg': None,
        'task_template_id': '4' * 24,
        'target_collection_id': '3' * 24,
        'target_collection': {'id': '3' * 24, 'slug': 'test', 'title': 'Test'},
        'task_template': {
            'id': '4' * 24,
            'name': 'template',
            'title': {'ru': 'Шаблон'},
            'defaults': {
                'batch_size': 2,
                'max_jobs_count_at_same_time': 3,
                'max_retries': 4,
                'retry_delay': 5,
                'ttl': 50,
            },
        },
        'fun': 'test.ping',
        'user': SYSTEM_SHORT_USER.model_dump(mode='json'),
        'status': {**TIMES, 'type': status, 'data': {'reason': 'test'}},
        'pillars': {'key': [1, 'value']},
        'minions_count': {'total': 3, 'pending': 0, 'busy': 0, 'in_work': 0, 'success': 0, 'failed': 0},
    }


def minion_data(status: str) -> dict:
    return {
        **TIMES,
        'id': '5' * 24,
        'obj_id': OBJECT_ID,
        'minion_inner_id': '6' * 24,
        'minion_id': 'client',
        'master': 'master',
        'start_last_dt': None,
        'finished_dt': None,
        'check_unactive_last_job_dt': None,
        'last_activity': None,
        'count_runs': 1,
        'jobs': {'123': 'success'},
        'status': status,
    }


async def forward(handler: PubSubMessageHandler, data: dict) -> dict:
    message = json.dumps({**data, '_id': data['id']}).encode()
    return await handler.handle_message(
        {
            'type': 'pmessage',
            'pattern': handler.channel,
            'channel': handler.channel.replace('*', data['id']),
            'data': message,
        }
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ('kind', 'status', 'condition'),
    [
        ('policy', 'created', None),
        ('policy', 'running', 'only_success'),
        ('policy', 'wait_minions', 'any'),
        ('policy', 'stopping', None),
        ('policy', 'stopped', None),
        ('task', 'finished', None),
    ],
)
async def test_list_and_card_notifications(kind: str, status: str, condition: str | None) -> None:
    data = object_data(status)
    if kind == 'policy':
        model, minion = PolicyModel, PolicyMinionModel
        data.update(weight=42, parent_id=PARENT_ID if condition else None, condition=condition)
        data['minions_count'].update(blocked=1, unreachable=2)
    else:
        model, minion = TaskModel, TaskMinionModel
        data['minions_count']['success'] = 3
        data['target_query'] = {'master': 'test'}

    handlers = _list_handlers(kind, model) + _card_handlers(kind, PyObjectId(OBJECT_ID), model, minion)
    subscriptions = {h.channel: h for h in handlers if h.message_tag == kind}
    assert set(subscriptions) == {f'{kind}:*:create', f'{kind}:*:update', f'{kind}:{OBJECT_ID}:update'}
    for handler in subscriptions.values():
        assert await forward(handler, data) == data


@pytest.mark.anyio
@pytest.mark.parametrize('status', ['busy', 'blocked', 'unreachable'])
async def test_policy_minion_notifications(status: str) -> None:
    handlers = _card_handlers('policy', PyObjectId(OBJECT_ID), PolicyModel, PolicyMinionModel)
    subscriptions = {h.channel: h for h in handlers if h.message_tag == 'policy-minion'}
    for action in ('create', 'update'):
        handler = subscriptions[f'policy-minion:{OBJECT_ID}:*:{action}']
        data = minion_data(status)
        assert await forward(handler, data) == data


@pytest.mark.parametrize(
    ('model', 'data'),
    [
        (PolicyModel, object_data('finished')),
        (TaskModel, object_data('wait_minions')),
        (TaskMinionModel, minion_data('blocked')),
        (TaskMinionModel, minion_data('unreachable')),
    ],
)
def test_reject_status_of_other_resource(model: type, data: dict) -> None:
    with pytest.raises(ValidationError) as error:
        model.model_validate(data)
    assert all(item['loc'][0] == 'status' for item in error.value.errors())


def test_reject_obsolete_policy_condition() -> None:
    with pytest.raises(ValidationError) as error:
        PolicyModel.model_validate({**object_data('created'), 'parent_id': PARENT_ID, 'condition': 'only_failed'})
    assert error.value.errors()[0]['loc'] == ('condition',)
