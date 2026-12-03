"""Explicit, bounded credential metadata checks; never makes AI generations."""
import asyncio
import re

import anthropic
import httpx
import httpx2
from job_radar.platform import anthropic_api
from job_radar.platform.provider_protocol import object_json

MAX_RESPONSE=65536
TOTAL_TIMEOUT=12


async def check(kind,token,transport=None):
    if kind == 'anthropic':
        return await check_anthropic(token, transport)
    if kind != 'telegram':
        return {'status':'unavailable'}
    if not isinstance(token,str) or any(ord(c)<33 or ord(c)>126 for c in token) or not re.fullmatch(r'[0-9]{1,20}:[A-Za-z0-9_-]{20,200}',token):
        return {'status':'invalid'}
    url=f'https://api.telegram.org/bot{token}/getMe'
    headers={'Accept-Encoding':'identity'}
    try:
        async with asyncio.timeout(TOTAL_TIMEOUT), httpx.AsyncClient(transport=transport,timeout=httpx.Timeout(10,connect=5),follow_redirects=False,trust_env=False) as client:
            async with client.stream('POST',url,headers=headers) as response:
                if response.status_code in {401,403}:
                    return {'status':'invalid'}
                if response.status_code != 200 or response.headers.get('content-encoding','identity').lower() not in {'','identity'}:
                    return {'status':'unavailable'}
                content=bytearray()
                if response.is_stream_consumed:
                    if len(response.content)>MAX_RESPONSE:
                        return {'status':'unavailable'}
                    content.extend(response.content)
                else:
                    async for chunk in response.aiter_raw(chunk_size=8192):
                        if len(content)+len(chunk)>MAX_RESPONSE:
                            return {'status':'unavailable'}
                        content.extend(chunk)
                data=object_json(content.decode('utf-8'))
        if not isinstance(data,dict):
            return {'status':'unavailable'}
        if data.get('ok') is not True:
            return {'status':'invalid' if data.get('error_code') in {401,403} else 'unavailable'}
        identity=data.get('result')
        if not isinstance(identity,dict) or type(identity.get('id')) is not int or identity.get('is_bot') is not True or not isinstance(identity.get('username'),str) or not re.fullmatch(r'[A-Za-z0-9_]{1,32}',identity['username']):
            return {'status':'unavailable'}
        return {'status':'valid','username':identity['username'],'bot_id':identity['id']}
    except (httpx.HTTPError,TimeoutError,ValueError,TypeError,RecursionError,UnicodeError,OverflowError):
        return {'status':'unavailable'}


async def check_anthropic(token, transport=None):
    """List one model: free, generation-less proof that the key authenticates."""
    if not isinstance(token,str) or not re.fullmatch(r'[\x21-\x7e]{20,400}', token):
        return {'status':'invalid'}
    try:
        http = anthropic.DefaultAsyncHttpxClient(transport=transport, timeout=httpx2.Timeout(10, connect=5),
                                                 follow_redirects=False, trust_env=False)
        async with asyncio.timeout(TOTAL_TIMEOUT), anthropic.AsyncAnthropic(
                api_key=token, http_client=http, max_retries=0, base_url=anthropic_api.base_url()) as client:
            raw = await client.models.with_raw_response.list(limit=1)
            body = raw.http_response.content
        # Only a well-formed model list proves the key; the body itself is discarded.
        if len(body) > MAX_RESPONSE:
            return {'status':'unavailable'}
        data = object_json(body.decode('utf-8'))
        if not isinstance(data, dict) or not isinstance(data.get('data'), list):
            return {'status':'unavailable'}
    except anthropic.APIStatusError as exc:
        code = anthropic_api.failure_code(exc.status_code, exc.type, exc.error_code)
        return {'status': FAILURE_STATUSES.get(code, 'unavailable')}
    except (anthropic.APIError, httpx2.HTTPError, TimeoutError, ValueError, TypeError, AttributeError, KeyError, RecursionError, UnicodeError):
        return {'status':'unavailable'}
    return {'status':'valid'}


FAILURE_STATUSES = {
    'anthropic_invalid': 'invalid', 'anthropic_credit': 'insufficient_funds',
    'anthropic_limit': 'budget_exhausted', 'anthropic_forbidden': 'blocked',
}


def record_failure(store, user_id, revision, code):
    status = FAILURE_STATUSES.get(code)
    if status and revision:
        from job_radar.storage.repository import now
        with store.transaction():
            if store.secret_status(user_id).get('anthropic') == revision:
                store.db.execute('INSERT INTO connection_checks VALUES (?,?,?,?,?) ON CONFLICT(user_id,kind) DO UPDATE SET secret_updated_at=excluded.secret_updated_at,status=excluded.status,checked_at=excluded.checked_at',
                                 (user_id, 'anthropic', revision, status, now()))


def record_success(store, user_id, revision):
    # A successful paid request clears a previous failure, not a metadata check.
    with store.transaction():
        store.db.execute("DELETE FROM connection_checks WHERE user_id=? AND kind='anthropic' AND secret_updated_at=? AND status IN ('invalid','expired','insufficient_funds','budget_exhausted','blocked')", (user_id, revision))
